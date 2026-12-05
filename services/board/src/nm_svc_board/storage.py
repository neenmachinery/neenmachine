"""Canonical board persistence and transaction ownership."""

import json
import sqlite3
from contextlib import closing, contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from nm_core.db import connect

from .model import BoardError
from .scene import identity_claims

BUSY_TIMEOUT_MS = 5000


def _connection(
    database: Path | None = None, *, read_only: bool = False
) -> sqlite3.Connection:
    if database is None:
        if read_only:
            raise ValueError("read-only board connection requires a database path")
        db = connect("board")
    else:
        mode = "ro" if read_only else "rw"
        db = sqlite3.connect(f"{database.as_uri()}?mode={mode}", uri=True)
    try:
        db.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        db.execute("PRAGMA foreign_keys = ON")
        if db.execute("PRAGMA foreign_keys").fetchone() != (1,):
            raise BoardError(503, "board_database_unavailable", "foreign_keys")
        db.row_factory = sqlite3.Row
    except BaseException:
        db.close()
        raise
    return db


@contextmanager
def _transaction(*, write: bool = False, connection=None):
    try:
        with (
            closing(_connection()) if connection is None else nullcontext(connection)
        ) as db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield db
            except BaseException:
                db.rollback()
                raise
            else:
                db.commit()
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 0xFF in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        ):
            raise BoardError(
                503, "database_busy", "board database is busy; retry shortly."
            ) from exc
        raise


def _now(previous: str | None = None) -> str:
    value = datetime.now(UTC)
    if previous is not None:
        value = max(value, datetime.fromisoformat(previous) + timedelta(microseconds=1))
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _insert(db: sqlite3.Connection, table: str, values: dict) -> sqlite3.Cursor:
    columns = ",".join(values)
    return db.execute(
        f"INSERT INTO {table}({columns}) VALUES ({','.join('?' for _ in values)})",
        tuple(values.values()),
    )


def _board(db: sqlite3.Connection, board_id: str) -> sqlite3.Row:
    row = db.execute(
        "SELECT id,title,revision,created_at,updated_at,created_by,created_login,updated_by,updated_login "
        "FROM boards WHERE id = ?",
        (board_id,),
    ).fetchone()
    if row is None:
        raise BoardError(404, "board_not_found", f"board {board_id} was not found.")
    return row


ELEMENT_SCHEMA = """
CREATE TABLE boards (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  revision INTEGER NOT NULL CHECK (revision >= 0),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  created_by TEXT NOT NULL,
  created_login TEXT,
  updated_by TEXT NOT NULL,
  updated_login TEXT,
  legacy_group_facts_json TEXT NOT NULL DEFAULT '{}'
    CHECK (length(CAST(legacy_group_facts_json AS BLOB)) <= 262144)
);
CREATE TABLE board_elements (
  board_id TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
  element_id TEXT NOT NULL,
  revision INTEGER NOT NULL CHECK (revision > 0),
  element_json TEXT,
  tombstone_json TEXT CHECK ((element_json IS NULL) != (tombstone_json IS NULL)),
  cluster_id TEXT,
  actor_kind TEXT NOT NULL,
  actor_name TEXT NOT NULL,
  actor_login TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (board_id, element_id)
);
CREATE TABLE board_operations (
  cursor INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT NOT NULL UNIQUE,
  board_id TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
  board_revision INTEGER NOT NULL,
  actor_kind TEXT NOT NULL,
  actor_name TEXT NOT NULL,
  actor_login TEXT,
  summary TEXT NOT NULL,
  forward_json TEXT NOT NULL,
  inverse_json TEXT,
  revisions_json TEXT NOT NULL,
  closure_json TEXT NOT NULL,
  occurred_at TEXT NOT NULL
);
CREATE INDEX board_operations_board_cursor ON board_operations(board_id, cursor);
"""
ELEMENT_TABLES = ("boards", "board_elements", "board_operations")


def element_rows(db: sqlite3.Connection, board_id: str) -> dict[str, sqlite3.Row]:
    return {
        row["element_id"]: row
        for row in db.execute(
            "SELECT * FROM board_elements WHERE board_id = ? ORDER BY rowid",
            (board_id,),
        )
    }


def _rowid_space(db, count):
    maximum = db.execute(
        "SELECT coalesce(max(rowid), 0) FROM board_elements"
    ).fetchone()[0]
    if maximum + count > 2**63 - 1:
        # Snapshot the keys before changing rowids; each temporary key is unused.
        rows = db.execute(
            "SELECT rowid FROM board_elements ORDER BY board_id, rowid"
        ).fetchall()
        db.executemany(
            "UPDATE board_elements SET rowid=? WHERE rowid=?",
            ((-i, row[0]) for i, row in enumerate(rows, 1)),
        )
        db.execute("UPDATE board_elements SET rowid=-rowid")
        maximum = len(rows)
    return maximum


def persist_element_order(db, board_id, ids):
    if len(ids) != len(set(ids)) or set(ids) != element_rows(db, board_id).keys():
        raise ValueError("order must cover every board row exactly once")
    maximum = _rowid_space(db, len(ids))
    db.executemany(
        "UPDATE board_elements SET rowid=? WHERE board_id=? AND element_id=?",
        ((i, board_id, identifier) for i, identifier in enumerate(ids, maximum + 1)),
    )


def operation_fact(elements, moves):
    return {"elements": elements, "moves": moves}


def operation_rows(db: sqlite3.Connection, board_id: str, after: int, limit: int):
    return db.execute(
        "SELECT * FROM board_operations WHERE board_id = ? AND cursor > ? ORDER BY cursor LIMIT ?",
        (board_id, after, limit),
    ).fetchall()


def append_operation(
    db,
    board,
    actor,
    summary,
    forward,
    inverse,
    revisions,
    closure_ids,
    clusters,
    moves,
    inverse_moves,
):
    board_id = board["id"]
    revision, now, operation_id = (
        board["revision"] + 1,
        _now(board["updated_at"]),
        uuid4().hex,
    )
    additions = revisions.values()
    if 1 in additions:
        _rowid_space(db, sum(rev == 1 for rev in additions))
    for identifier, element in forward.items():
        db.execute(
            """INSERT INTO board_elements (board_id, element_id, revision, element_json,
                   tombstone_json, cluster_id, actor_kind, actor_name, actor_login, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(board_id, element_id) DO UPDATE SET revision=excluded.revision,
                   element_json=excluded.element_json, tombstone_json=excluded.tombstone_json,
                   actor_kind=excluded.actor_kind,
                   actor_name=excluded.actor_name, actor_login=excluded.actor_login,
                   updated_at=excluded.updated_at""",
            (
                board_id,
                identifier,
                revisions[identifier],
                _json(element) if element is not None else None,
                _json(identity_claims(inverse[identifier]))
                if element is None
                else None,
                clusters.get(identifier),
                actor.kind,
                actor.name,
                actor.login,
                now,
            ),
        )
    cursor = _insert(
        db,
        "board_operations",
        {
            "id": operation_id,
            "board_id": board_id,
            "board_revision": revision,
            "actor_kind": actor.kind,
            "actor_name": actor.name,
            "actor_login": actor.login,
            "summary": summary,
            "forward_json": _json(operation_fact(forward, moves)),
            "inverse_json": _json(operation_fact(inverse, inverse_moves)),
            "revisions_json": _json(revisions),
            "closure_json": _json(closure_ids),
            "occurred_at": now,
        },
    ).lastrowid
    db.execute(
        "UPDATE boards SET revision=?, updated_at=?, updated_by=?, updated_login=? WHERE id=?",
        (revision, now, actor.name, actor.login, board_id),
    )
    return {
        "board_revision": revision,
        "cursor": cursor,
        "operation_id": operation_id,
        "element_revisions": revisions,
        "elements": forward,
    }
