"""One transactional owner for board documents, versions, and live turns."""

import json
import math
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from nm_core.db import connect

from .model import Author, BoardError
from .render import image_warnings
from .scene import Bounds, element_bounds, validate_scene

BUSY_TIMEOUT_MS = 5000
_EMPTY_STRUCTURE = {"format": "board/v1", "items": []}
_EMPTY_LAYOUT = {"anchor": None, "items": [], "bounds": None}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS boards (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  version INTEGER NOT NULL CHECK (version > 0),
  human_scene_json TEXT NOT NULL,
  structure_json TEXT NOT NULL,
  layout_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  created_by TEXT NOT NULL,
  created_login TEXT,
  updated_by TEXT NOT NULL,
  updated_login TEXT
);
CREATE TABLE IF NOT EXISTS board_turns (
  id TEXT PRIMARY KEY,
  board_id TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
  state TEXT NOT NULL CHECK (state IN ('waiting','active','finished','taken_back','undone')),
  agent_name TEXT,
  base_version INTEGER NOT NULL,
  base_structure_json TEXT NOT NULL,
  base_layout_json TEXT NOT NULL,
  last_version INTEGER NOT NULL,
  finished_version INTEGER,
  summary TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  claimed_at TEXT,
  finished_at TEXT,
  undone_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS board_turns_one_open ON board_turns(board_id) WHERE state IN ('waiting','active');
CREATE INDEX IF NOT EXISTS board_turns_board_created ON board_turns(board_id, created_at DESC);
CREATE TABLE IF NOT EXISTS board_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  board_id TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
  version INTEGER NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('board_created','human_saved','agent_handoff','agent_claimed','agent_applied','agent_finished','agent_taken_back','agent_undone')),
  turn_id TEXT REFERENCES board_turns(id),
  actor_kind TEXT NOT NULL CHECK (actor_kind IN ('human','agent')),
  actor_name TEXT NOT NULL,
  actor_login TEXT,
  summary TEXT NOT NULL DEFAULT '',
  occurred_at TEXT NOT NULL,
  UNIQUE(board_id, version)
);
CREATE INDEX IF NOT EXISTS board_events_board_history ON board_events(board_id, id DESC);
CREATE TABLE IF NOT EXISTS board_changes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  board_id TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
  version INTEGER NOT NULL,
  kind TEXT NOT NULL,
  turn_state TEXT NOT NULL CHECK (turn_state IN ('human','agent_waiting','agent_active')),
  turn_id TEXT,
  agent_name TEXT,
  actor_kind TEXT NOT NULL,
  actor_name TEXT NOT NULL,
  summary TEXT NOT NULL DEFAULT '',
  occurred_at TEXT NOT NULL,
  UNIQUE(board_id, version)
);
CREATE INDEX IF NOT EXISTS board_changes_board_cursor ON board_changes(board_id, id);
"""


def _connection() -> sqlite3.Connection:
    db = connect("board")
    try:
        db.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        db.execute("PRAGMA foreign_keys = ON")
        db.row_factory = sqlite3.Row
    except BaseException:
        db.close()
        raise
    return db


def initialize() -> None:
    with closing(_connection()) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)
        except BaseException:
            db.rollback()
            raise
        else:
            db.commit()


@contextmanager
def _transaction(*, write: bool = False):
    try:
        with closing(_connection()) as db:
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
    row = db.execute("SELECT * FROM boards WHERE id = ?", (board_id,)).fetchone()
    if row is None:
        raise BoardError(404, "board_not_found", f"board {board_id} was not found.")
    return row


def _open_turn(db: sqlite3.Connection, board_id: str) -> sqlite3.Row | None:
    return db.execute(
        "SELECT id,state,agent_name FROM board_turns WHERE board_id = ? AND state IN ('waiting','active')",
        (board_id,),
    ).fetchone()


def _turn(row: sqlite3.Row | None) -> dict:
    if row is None:
        return {"state": "human", "turn_id": None, "agent": None}
    return {
        "state": "agent_waiting" if row["state"] == "waiting" else "agent_active",
        "turn_id": row["id"],
        "agent": row["agent_name"],
    }


def _cursor(db: sqlite3.Connection) -> int:
    return db.execute("SELECT COALESCE(MAX(id),0) FROM board_changes").fetchone()[0]


def _summary(row: sqlite3.Row, turn: sqlite3.Row | None) -> dict:
    return {
        "id": row["id"],
        "title": row["title"],
        "version": row["version"],
        "turn": _turn(turn),
        "updated_at": row["updated_at"],
    }


def _document(db: sqlite3.Connection, row: sqlite3.Row) -> dict:
    turn = _open_turn(db, row["id"])
    elements = json.loads(row["human_scene_json"])
    warnings = image_warnings(elements)
    return {
        **_summary(row, turn),
        "elements": elements,
        "structure": json.loads(row["structure_json"]),
        "layout": json.loads(row["layout_json"]),
        "change_cursor": _cursor(db),
        "image": {
            "media_type": "image/png",
            "url": f"/board/api/boards/{row['id']}/render.png?version={row['version']}",
            "warnings": warnings,
        },
    }


def _record(
    db: sqlite3.Connection,
    board_id: str,
    version: int,
    kind: str,
    author: Author,
    occurred_at: str,
    turn: sqlite3.Row | None = None,
) -> None:
    turn_view = _turn(turn)
    _insert(
        db,
        "board_events",
        {
            "board_id": board_id,
            "version": version,
            "kind": kind,
            "turn_id": turn_view["turn_id"],
            "actor_kind": author.kind,
            "actor_name": author.name,
            "actor_login": author.login,
            "summary": "",
            "occurred_at": occurred_at,
        },
    )
    _insert(
        db,
        "board_changes",
        {
            "board_id": board_id,
            "version": version,
            "kind": kind,
            "turn_state": turn_view["state"],
            "turn_id": turn_view["turn_id"],
            "agent_name": turn_view["agent"],
            "actor_kind": author.kind,
            "actor_name": author.name,
            "summary": "",
            "occurred_at": occurred_at,
        },
    )
    db.execute(
        "DELETE FROM board_changes WHERE id NOT IN (SELECT id FROM board_changes ORDER BY id DESC LIMIT 10000)"
    )


def create_board(title: str, author: Author) -> dict:
    with _transaction(write=True) as db:
        board_id, now = uuid4().hex, _now()
        _insert(
            db,
            "boards",
            {
                "id": board_id,
                "title": title,
                "version": 1,
                "human_scene_json": "[]",
                "structure_json": _json(_EMPTY_STRUCTURE),
                "layout_json": _json(_EMPTY_LAYOUT),
                "created_at": now,
                "updated_at": now,
                "created_by": author.name,
                "created_login": author.login,
                "updated_by": author.name,
                "updated_login": author.login,
            },
        )
        _record(db, board_id, 1, "board_created", author, now)
        return _document(db, _board(db, board_id))


def list_boards(limit: int, offset: int) -> dict:
    with _transaction() as db:
        total = db.execute("SELECT count(1) FROM boards").fetchone()[0]
        rows = db.execute(
            "SELECT * FROM boards ORDER BY updated_at DESC,id LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        return {
            "items": [_summary(row, _open_turn(db, row["id"])) for row in rows],
            "total": total,
            "limit": limit,
            "offset": offset,
        }


def get_document(board_id: str) -> dict:
    with _transaction() as db:
        return _document(db, _board(db, board_id))


def _overlap(elements: list[dict], layout: dict) -> None:
    semantic = layout.get("bounds")
    if not semantic:
        return
    semantic_bounds = Bounds(
        float(semantic["min_x"]),
        float(semantic["min_y"]),
        float(semantic["max_x"]),
        float(semantic["max_y"]),
    )
    human_bounds = [element_bounds(element) for element in elements]
    if human_bounds:
        combined = Bounds(
            min(semantic_bounds.min_x, *(item.min_x for item in human_bounds)),
            min(semantic_bounds.min_y, *(item.min_y for item in human_bounds)),
            max(semantic_bounds.max_x, *(item.max_x for item in human_bounds)),
            max(semantic_bounds.max_y, *(item.max_y for item in human_bounds)),
        )
        if combined.width + 96 > 4096 or combined.height + 96 > 4096:
            raise BoardError(
                413,
                "board_too_large",
                f"combined board measures {math.ceil(combined.width + 96)} × {math.ceil(combined.height + 96)} CSS pixels including padding; the limit is 4096 × 4096.",
            )
    reserved = Bounds(
        semantic_bounds.min_x - 64,
        semantic_bounds.min_y - 64,
        semantic_bounds.max_x + 64,
        semantic_bounds.max_y + 64,
    )
    conflicts = []
    for element in elements:
        bounds = element_bounds(element)
        if (
            bounds.min_x < reserved.max_x
            and bounds.max_x > reserved.min_x
            and bounds.min_y < reserved.max_y
            and bounds.max_y > reserved.min_y
        ):
            conflicts.append(element["id"])
    if conflicts:
        raise BoardError(
            409,
            "scene_overlaps_agent_layer",
            "human elements overlap the reserved agent region; move or undo those marks, then retry.",
            fields={"element_ids": conflicts},
        )


def save_human(board_id: str, version: int, raw_elements, author: Author) -> dict:
    if author.kind != "human":
        raise BoardError(
            403,
            "agent_cannot_edit_scene",
            "agents cannot create or edit the human scene.",
        )
    elements, _ = validate_scene(raw_elements)
    with _transaction(write=True) as db:
        row = _board(db, board_id)
        turn = _open_turn(db, board_id)
        current = _summary(row, turn)
        if row["version"] != version:
            raise BoardError(
                409,
                "stale_version",
                f"board changed since version {version}; read version {row['version']} before retrying.",
                current,
            )
        if turn is not None:
            raise BoardError(
                409,
                "turn_conflict",
                "the agent owns this board turn; wait, take it back, or undo before editing.",
                current,
            )
        _overlap(elements, json.loads(row["layout_json"]))
        next_version, now = version + 1, _now(row["updated_at"])
        result = db.execute(
            "UPDATE boards SET version = ?, human_scene_json = ?, updated_at = ?, updated_by = ?, updated_login = ? WHERE id = ? AND version = ?",
            (
                next_version,
                _json(elements),
                now,
                author.name,
                author.login,
                board_id,
                version,
            ),
        )
        if result.rowcount != 1:
            latest = _board(db, board_id)
            raise BoardError(
                409,
                "stale_version",
                f"board changed since version {version}; read version {latest['version']} before retrying.",
                _summary(latest, _open_turn(db, board_id)),
            )
        _record(db, board_id, next_version, "human_saved", author, now)
        return _document(db, _board(db, board_id))


def render_source(board_id: str, version: int) -> list[dict]:
    with _transaction() as db:
        row = _board(db, board_id)
        if row["version"] != version:
            raise BoardError(
                409,
                "stale_version",
                f"board changed since version {version}; read version {row['version']} before retrying.",
                _summary(row, _open_turn(db, board_id)),
            )
        return json.loads(row["human_scene_json"])


def read_board(board_id: str) -> dict:
    with _transaction() as db:
        row = _board(db, board_id)
        elements = json.loads(row["human_scene_json"])
        kinds = {
            kind: sum(element["type"] == kind for element in elements)
            for kind in ("freedraw", "text", "frame")
        }
        shapes = sum(
            element["type"] in {"rectangle", "ellipse", "diamond", "line", "arrow"}
            for element in elements
        )
        return {
            "id": row["id"],
            "title": row["title"],
            "version": row["version"],
            "change_cursor": _cursor(db),
            "turn": _turn(_open_turn(db, board_id)),
            "human_summary": {
                "freedraw": kinds["freedraw"],
                "text": kinds["text"],
                "shapes": shapes,
                "frames": kinds["frame"],
                "text_content": [
                    element["text"] if element["type"] == "text" else element["name"]
                    for element in elements
                    if element["type"] == "text"
                    or element["type"] == "frame"
                    and element.get("name")
                ],
            },
            "structure_text": "format board/v1\n",
            "image": {
                "media_type": "image/png",
                "url": f"/board/api/boards/{board_id}/render.png?version={row['version']}",
                "warnings": image_warnings(elements),
            },
        }
