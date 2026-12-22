"""Canonical board persistence and transaction ownership."""

import json
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unicodedata import category
from uuid import uuid4

from nm_core.db import connect, connect_file, transaction

from .model import MAX_INTEGER, Author, BoardError
from .scene import identity_claims


def _connection(database: Path | None = None, *, read_only: bool = False):
    if database is None:
        return connect("board")
    return connect_file(database, read_only=read_only)


@contextmanager
def _transaction(*, write: bool = False):
    with closing(_connection()) as db, transaction(db, write=write):
        yield db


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


def _board(db: sqlite3.Connection, board_id: str) -> dict:
    """The one gate for per-board routes: missing is 404, trashed is 410."""
    row = db.execute(
        "SELECT id,title,revision,created_at,updated_at,created_by,created_login,updated_by,updated_login,"
        "deleted_at FROM boards WHERE id = ?",
        (board_id,),
    ).fetchone()
    if row is None:
        raise BoardError(404, "board_not_found", f"board {board_id} was not found.")
    board = dict(row)
    if board.pop("deleted_at") is not None:
        raise trashed(board_id)
    return board


def trashed(board_id: str) -> BoardError:
    return BoardError(
        410,
        "board_trashed",
        f"board {board_id} is in trash; restore it at /board/trash.",
    )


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
# v3 is ELEMENT_SCHEMA followed by TRASH_SCHEMA, applied as the v2->v3 startup step.
TRASH_SCHEMA = """
ALTER TABLE boards ADD COLUMN deleted_at TEXT;
CREATE INDEX boards_trash ON boards(deleted_at) WHERE deleted_at IS NOT NULL;
"""
# v4 is v3 followed by ACTIVITY_SCHEMA, applied as the v3->v4 startup step.
ACTIVITY_SCHEMA = """
CREATE TABLE activity_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL CHECK (kind IN
    ('board_created','board_renamed','board_updated','board_trashed','board_restored')),
  object_id TEXT NOT NULL CHECK
    (length(object_id) = 32 AND object_id NOT GLOB '*[^0-9a-f]*'),
  event_title TEXT NOT NULL,
  author_name TEXT,
  author_login TEXT,
  occurred_at TEXT NOT NULL,
  metadata_json TEXT NOT NULL
    CHECK (length(CAST(metadata_json AS BLOB)) <= 20480),
  CHECK (author_name IS NOT NULL OR author_login IS NULL)
);
"""
MAX_ACTIVITY_METADATA_BYTES = 20_480
ACTIVITY_FEED_LIMIT = 200
ACTIVITY_EVENT_KINDS = frozenset(
    (
        "board_created",
        "board_renamed",
        "board_updated",
        "board_trashed",
        "board_restored",
    )
)
_ACTIVITY_CHANGE_TYPES = {
    "board_created": "created",
    "board_renamed": "renamed",
    "board_updated": "updated",
    "board_trashed": "trashed",
    "board_restored": "restored",
}
_HEX32 = re.compile(r"[0-9a-f]{32}")
_UTC_STAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z"
)
_DISALLOWED_UNICODE = frozenset(("Cc", "Cf", "Cs"))
_MAX_EVENT_TITLE_CHARS = 500
_MAX_EVENT_TITLE_BYTES = 2000
_MAX_BOARD_TITLE_CHARS = 200
_MAX_BOARD_TITLE_BYTES = 800
_MAX_CHANGE_SUMMARY_CHARS = 500
_MAX_CHANGE_SUMMARY_BYTES = 2000
_MAX_AUTHOR_NAME_CHARS = 100
_MAX_AUTHOR_NAME_BYTES = 400
_MAX_AUTHOR_LOGIN_CHARS = 320
_MAX_AUTHOR_LOGIN_BYTES = 1280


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


def _has_disallowed_unicode(value: str) -> bool:
    return any(category(char) in _DISALLOWED_UNICODE for char in value)


def _utf8_bytes(value: str, detail: str, code: str = "invalid_request") -> bytes:
    try:
        return value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise BoardError(422, code, detail) from exc


def validate_activity_author(
    author: Author | None, *, required: bool
) -> tuple[str | None, str | None]:
    if author is None:
        if required:
            raise BoardError(
                422, "invalid_request", "activity event requires an author."
            )
        return None, None
    if not required:
        raise BoardError(
            422, "invalid_request", "activity event kind does not accept an author."
        )
    if not isinstance(author, Author):
        raise BoardError(422, "invalid_request", "invalid activity event author.")
    name, login = author.name, author.login
    if (
        not isinstance(name, str)
        or not name.strip()
        or not 1 <= len(name) <= _MAX_AUTHOR_NAME_CHARS
        or not name.isprintable()
        or _has_disallowed_unicode(name)
    ):
        raise BoardError(
            422,
            "invalid_request",
            "author name must be 1–100 printable characters and at most 400 UTF-8 bytes.",
        )
    if (
        len(_utf8_bytes(name, "author name must be valid Unicode."))
        > _MAX_AUTHOR_NAME_BYTES
    ):
        raise BoardError(
            422,
            "invalid_request",
            "author name must be 1–100 printable characters and at most 400 UTF-8 bytes.",
        )
    if login is not None:
        if (
            not isinstance(login, str)
            or not login.strip()
            or not 1 <= len(login) <= _MAX_AUTHOR_LOGIN_CHARS
            or not login.isprintable()
            or _has_disallowed_unicode(login)
        ):
            raise BoardError(
                422,
                "invalid_request",
                "author login must be 1–320 printable characters and at most 1280 UTF-8 bytes.",
            )
        if (
            len(_utf8_bytes(login, "author login must be valid Unicode."))
            > _MAX_AUTHOR_LOGIN_BYTES
        ):
            raise BoardError(
                422,
                "invalid_request",
                "author login must be 1–320 printable characters and at most 1280 UTF-8 bytes.",
            )
    return name, login


def validate_change_summary(summary: object) -> str:
    if (
        not isinstance(summary, str)
        or not summary.strip()
        or not 1 <= len(summary) <= _MAX_CHANGE_SUMMARY_CHARS
    ):
        raise BoardError(
            422,
            "invalid_operation",
            "expected an operation summary of 1–500 characters",
        )
    encoded = _utf8_bytes(
        summary, "summary must be valid Unicode", code="invalid_operation"
    )
    if len(encoded) > _MAX_CHANGE_SUMMARY_BYTES:
        raise BoardError(
            422,
            "invalid_operation",
            "summary must be at most 2000 UTF-8 bytes",
        )
    return summary


def _validate_board_title(title: object) -> str:
    if (
        not isinstance(title, str)
        or not title.strip()
        or not 1 <= len(title) <= _MAX_BOARD_TITLE_CHARS
        or _has_disallowed_unicode(title)
    ):
        raise BoardError(
            422,
            "invalid_request",
            "board title must be 1–200 valid characters without control or format characters.",
        )
    if (
        len(_utf8_bytes(title, "board title must be valid Unicode."))
        > _MAX_BOARD_TITLE_BYTES
    ):
        raise BoardError(
            422, "invalid_request", "board title must be at most 800 UTF-8 bytes."
        )
    return title


def _validate_occurred_at(value: object) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 27
        or not _UTC_STAMP.fullmatch(value)
    ):
        raise BoardError(
            422, "invalid_request", "occurred_at must be a canonical UTC timestamp."
        )
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise BoardError(
            422, "invalid_request", "occurred_at must be a canonical UTC timestamp."
        ) from exc
    if parsed.isoformat(timespec="microseconds").replace("+00:00", "Z") != value:
        raise BoardError(
            422, "invalid_request", "occurred_at must be a canonical UTC timestamp."
        )
    return value


def _encode_activity_metadata(metadata: dict[str, object]) -> str:
    try:
        encoded = json.dumps(
            metadata,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise BoardError(
            422, "invalid_request", "activity event metadata must be valid UTF-8 JSON."
        ) from exc
    if len(encoded) > MAX_ACTIVITY_METADATA_BYTES:
        raise BoardError(
            422,
            "invalid_request",
            f"activity event metadata exceeds {MAX_ACTIVITY_METADATA_BYTES} UTF-8 bytes.",
        )
    return encoded.decode("utf-8")


def _prepare_activity_event(
    *,
    kind: str,
    object_id: str,
    occurred_at: str,
    author: Author | None,
    object_title: str,
    revision: int,
    operation_id: str | None = None,
    change_summary: str | None = None,
) -> dict[str, object]:
    if not isinstance(kind, str) or kind not in ACTIVITY_EVENT_KINDS:
        raise BoardError(
            422, "invalid_request", "unsupported board activity event kind."
        )
    if not isinstance(object_id, str) or not _HEX32.fullmatch(object_id):
        raise BoardError(
            422, "invalid_request", "activity event object_id must be 32 lowercase hex."
        )
    stamp = _validate_occurred_at(occurred_at)
    if type(revision) is not int or not 0 <= revision <= MAX_INTEGER:
        raise BoardError(
            422,
            "invalid_request",
            "activity event revision must be a non-negative integer.",
        )
    title = _validate_board_title(object_title)
    requires_author = kind in ("board_created", "board_renamed", "board_updated")
    author_name, author_login = validate_activity_author(
        author, required=requires_author
    )

    if kind == "board_created":
        if revision != 0 or operation_id is not None or change_summary is not None:
            raise BoardError(
                422, "invalid_request", "invalid board_created event facts."
            )
        event_title = f"created {title}"
        metadata: dict[str, object] = {"object_title": title, "revision": 0}
    elif kind == "board_renamed":
        if operation_id is not None or change_summary is not None:
            raise BoardError(
                422, "invalid_request", "invalid board_renamed event facts."
            )
        event_title = f"renamed board to {title}"
        metadata = {"object_title": title, "revision": revision}
    elif kind == "board_updated":
        if not isinstance(operation_id, str) or not _HEX32.fullmatch(operation_id):
            raise BoardError(
                422,
                "invalid_request",
                "board_updated operation_id must be 32 lowercase hex.",
            )
        validated_summary = validate_change_summary(change_summary)
        event_title = f"updated {title}"
        metadata = {
            "change_summary": validated_summary,
            "object_title": title,
            "operation_id": operation_id,
            "revision": revision,
        }
    elif kind == "board_trashed":
        if operation_id is not None or change_summary is not None:
            raise BoardError(
                422, "invalid_request", "invalid board_trashed event facts."
            )
        event_title = f"moved {title} to trash"
        metadata = {"object_title": title, "revision": revision}
    else:  # board_restored
        if operation_id is not None or change_summary is not None:
            raise BoardError(
                422, "invalid_request", "invalid board_restored event facts."
            )
        event_title = f"restored {title}"
        metadata = {"object_title": title, "revision": revision}

    if (
        not 1 <= len(event_title) <= _MAX_EVENT_TITLE_CHARS
        or _has_disallowed_unicode(event_title)
        or len(_utf8_bytes(event_title, "event_title must be valid Unicode."))
        > _MAX_EVENT_TITLE_BYTES
    ):
        raise BoardError(
            422,
            "invalid_request",
            "activity event title must be 1–500 valid characters and at most 2000 UTF-8 bytes.",
        )

    return {
        "kind": kind,
        "object_id": object_id,
        "event_title": event_title,
        "author_name": author_name,
        "author_login": author_login,
        "occurred_at": stamp,
        "metadata_json": _encode_activity_metadata(metadata),
    }


def append_activity_event(
    db: sqlite3.Connection,
    *,
    kind: str,
    object_id: str,
    occurred_at: str,
    author: Author | None,
    object_title: str,
    revision: int,
    operation_id: str | None = None,
    change_summary: str | None = None,
) -> int:
    values = _prepare_activity_event(
        kind=kind,
        object_id=object_id,
        occurred_at=occurred_at,
        author=author,
        object_title=object_title,
        revision=revision,
        operation_id=operation_id,
        change_summary=change_summary,
    )
    row_id = _insert(db, "activity_events", values).lastrowid
    assert row_id is not None
    return row_id


def _serialize_activity_event(row: sqlite3.Row) -> dict[str, object]:
    author = (
        None
        if row["author_name"] is None
        else {"name": row["author_name"], "login": row["author_login"]}
    )
    return {
        "id": row["id"],
        "kind": row["kind"],
        "object_id": row["object_id"],
        "event_title": row["event_title"],
        "author": author,
        "occurred_at": row["occurred_at"],
        "metadata": json.loads(row["metadata_json"]),
    }


def list_activity_events(after: int, limit: int) -> dict[str, object]:
    with _transaction() as db:
        rows = db.execute(
            "SELECT id, kind, object_id, event_title, author_name, author_login, "
            "occurred_at, metadata_json FROM activity_events "
            "WHERE id > ? ORDER BY id ASC LIMIT ?",
            (after, limit + 1),
        ).fetchall()
    items = [_serialize_activity_event(row) for row in rows[:limit]]
    return {
        "events": items,
        "next_after": items[-1]["id"] if items else after,
        "has_more": len(rows) > limit,
    }


def _activity_change(kind: str, metadata: dict[str, object]) -> dict[str, object]:
    change_type = _ACTIVITY_CHANGE_TYPES[kind]
    if kind == "board_updated":
        return {
            "type": change_type,
            "revision": metadata["revision"],
            "operation_id": metadata["operation_id"],
            "object_title": metadata["object_title"],
            "change_summary": metadata["change_summary"],
        }
    return {
        "type": change_type,
        "revision": metadata["revision"],
        "object_title": metadata["object_title"],
    }


def activity_event_context(event_id: int) -> dict[str, object]:
    with _transaction() as db:
        row = db.execute(
            "SELECT id, kind, object_id, event_title, author_name, author_login, "
            "occurred_at, metadata_json FROM activity_events WHERE id = ?",
            (event_id,),
        ).fetchone()
        if row is None:
            raise BoardError(
                404, "event_not_found", "board activity event was not found."
            )
        event = _serialize_activity_event(row)
        metadata = event["metadata"]
        assert isinstance(metadata, dict)
        change = _activity_change(row["kind"], metadata)
        board_row = db.execute(
            "SELECT id, title, revision, updated_at, deleted_at FROM boards WHERE id = ?",
            (row["object_id"],),
        ).fetchone()
    if board_row is None:
        return {
            "type": "board_purged",
            "event": event,
            "board": None,
            "change": change,
        }
    board_id = board_row["id"]
    revision = board_row["revision"]
    if board_row["deleted_at"] is not None:
        return {
            "type": "board_trashed",
            "event": event,
            "board": {
                "id": board_id,
                "title": board_row["title"],
                "revision": revision,
                "updated_at": board_row["updated_at"],
                "url": "/board/trash",
                "render_url": None,
            },
            "change": change,
        }
    return {
        "type": "board_live",
        "event": event,
        "board": {
            "id": board_id,
            "title": board_row["title"],
            "revision": revision,
            "updated_at": board_row["updated_at"],
            "url": f"/board/{board_id}",
            "render_url": f"/board/api/boards/{board_id}/render.png?revision={revision}",
        },
        "change": change,
    }
