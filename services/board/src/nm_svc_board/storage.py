"""One transactional owner for board documents, versions, and live turns."""

import json
import math
import sqlite3
from contextlib import closing, contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from uuid import uuid4

from nm_core.db import connect

from .layout import local_layout
from .model import Author, BoardError
from .render import image_warnings, render_png
from .scene import Bounds, element_bounds, validate_scene
from .semantic import emit, parse

BUSY_TIMEOUT_MS = 5000
CHANGE_RETENTION = 10_000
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
            # Slice 3 removes this initializer. Never bootstrap v1 over a v2 board.
            if db.execute(
                "SELECT 1 FROM pragma_table_info('boards') WHERE name='revision'"
            ).fetchone():
                raise BoardError(
                    503,
                    "board_schema_mismatch",
                    "this integration head cannot serve migrated boards",
                )
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)
        except BaseException:
            db.rollback()
            raise
        else:
            db.commit()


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


@lru_cache(maxsize=8)
def _legacy_projection(
    board_id: str, version: int, structure: str, human: str, layout: str
) -> str:
    try:
        return _json(
            local_layout(
                board_id,
                json.loads(structure),
                json.loads(human),
                json.loads(layout).get("anchor"),
            )
        )
    except BoardError as exc:
        if exc.body["code"] not in {
            "layout_quality_failed",
            "board_too_large",
            "invalid_scene",
        }:
            raise
        return _json(
            {
                **_EMPTY_LAYOUT,
                "warning": {
                    **exc.body,
                    "code": "legacy_projection_failed",
                    "cause": exc.body["code"],
                    "recovery": "Hand the board to an agent to apply a smaller or simplified outline.",
                },
            }
        )


def _project_document(snapshot: dict) -> dict:
    layout = snapshot["layout"]
    if layout["items"] and "elements" not in layout:
        layout = json.loads(
            _legacy_projection(
                snapshot["id"],
                snapshot["version"],
                _json(snapshot["structure"]),
                _json(snapshot["elements"]),
                _json(layout),
            )
        )
        snapshot["layout"] = layout
        snapshot["image"]["warnings"] = image_warnings(
            snapshot["elements"] + layout.get("elements", [])
        )
        if "warning" in layout:
            snapshot["image"]["warnings"].append(layout["warning"])
    return snapshot


def _document(db: sqlite3.Connection, row: sqlite3.Row) -> dict:
    turn = _open_turn(db, row["id"])
    elements = json.loads(row["human_scene_json"])
    structure = json.loads(row["structure_json"])
    layout = json.loads(row["layout_json"])
    warnings = image_warnings(elements + layout.get("elements", []))
    return {
        **_summary(row, turn),
        "elements": elements,
        "structure": structure,
        "layout": layout,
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
    *,
    event_turn_id: str | None = None,
    summary: str = "",
) -> None:
    turn_view = _turn(_open_turn(db, board_id))
    _insert(
        db,
        "board_events",
        {
            "board_id": board_id,
            "version": version,
            "kind": kind,
            "turn_id": event_turn_id or turn_view["turn_id"],
            "actor_kind": author.kind,
            "actor_name": author.name,
            "actor_login": author.login,
            "summary": summary,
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
            "summary": summary,
            "occurred_at": occurred_at,
        },
    )
    db.execute(
        "DELETE FROM board_changes WHERE id NOT IN (SELECT id FROM board_changes ORDER BY id DESC LIMIT ?)",
        (CHANGE_RETENTION,),
    )


def stream_batch(board_id: str, after: int) -> dict:
    """Read reset state or all retained changes after one global cursor."""
    with _transaction() as db:
        board = _board(db, board_id)
        cursor = _cursor(db)
        first = db.execute("SELECT MIN(id) FROM board_changes").fetchone()[0]
        reason = None
        if after > cursor:
            reason = "cursor_ahead"
        elif after and first is not None and after < first - 1:
            reason = "cursor_pruned"
        if reason is not None:
            return {
                "reset": {
                    "board_id": board_id,
                    "reason": reason,
                    "current_cursor": cursor,
                    "current_version": board["version"],
                },
                "events": [],
            }
        rows = db.execute(
            "SELECT * FROM board_changes WHERE board_id=? AND id>? ORDER BY id",
            (board_id, after),
        ).fetchall()
        return {
            "reset": None,
            "events": [
                {
                    "cursor": row["id"],
                    "board_id": row["board_id"],
                    "version": row["version"],
                    "kind": row["kind"],
                    "turn": {
                        "state": row["turn_state"],
                        "turn_id": row["turn_id"],
                        "agent": row["agent_name"],
                    },
                    "actor": {
                        "kind": row["actor_kind"],
                        "name": row["actor_name"],
                    },
                    "summary": row["summary"],
                }
                for row in rows
            ],
        }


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
        snapshot = _document(db, _board(db, board_id))
    return _project_document(snapshot)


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
        snapshot = _document(db, _board(db, board_id))
    return _project_document(snapshot)


def _combined_extent(elements: list[dict], layout: dict) -> None:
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
    combined = (
        Bounds(
            min(semantic_bounds.min_x, *(item.min_x for item in human_bounds)),
            min(semantic_bounds.min_y, *(item.min_y for item in human_bounds)),
            max(semantic_bounds.max_x, *(item.max_x for item in human_bounds)),
            max(semantic_bounds.max_y, *(item.max_y for item in human_bounds)),
        )
        if human_bounds
        else semantic_bounds
    )
    if combined.width + 96 > 4096 or combined.height + 96 > 4096:
        raise BoardError(
            413,
            "board_too_large",
            f"combined board measures {math.ceil(combined.width + 96)} × {math.ceil(combined.height + 96)} CSS pixels including padding; the limit is 4096 × 4096.",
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
        layout = json.loads(row["layout_json"])
        if "elements" in layout:
            _combined_extent(elements, layout)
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
        snapshot = _document(db, _board(db, board_id))
    return _project_document(snapshot)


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
        snapshot = _document(db, row)
    snapshot = _project_document(snapshot)
    warning = snapshot["layout"].get("warning")
    if warning:
        raise BoardError(
            422,
            warning["code"],
            warning["detail"],
            fields={
                key: value
                for key, value in warning.items()
                if key not in {"code", "detail"}
            },
        )
    return snapshot["elements"] + snapshot["layout"].get("elements", [])


def read_board(board_id: str) -> dict:
    snapshot = get_document(board_id)
    elements = snapshot["elements"]
    return {
        **{
            key: snapshot[key]
            for key in ("id", "title", "version", "change_cursor", "turn", "image")
        },
        "human_summary": {
            **{
                kind: sum(e["type"] == kind for e in elements)
                for kind in ("freedraw", "text", "frame")
            },
            "shapes": sum(
                e["type"] in {"rectangle", "ellipse", "diamond", "line", "arrow"}
                for e in elements
            ),
            "text_content": [
                e["text"] if e["type"] == "text" else e["name"]
                for e in elements
                if e["type"] == "text" or e["type"] == "frame" and e.get("name")
            ],
        },
        "structure_text": emit(snapshot["structure"]),
    }


def _require_version(db: sqlite3.Connection, row: sqlite3.Row, version: int) -> None:
    if row["version"] != version:
        raise BoardError(
            409,
            "stale_version",
            f"board changed since version {version}; read version {row['version']} before retrying.",
            _summary(row, _open_turn(db, row["id"])),
        )


def _human(author: Author) -> None:
    if author.kind != "human":
        raise BoardError(
            403,
            "agent_cannot_edit_scene",
            "agents cannot hand off, take back, or undo a human-owned board.",
        )


def _agent(turn: sqlite3.Row, author: Author) -> None:
    if author.kind != "agent":
        raise BoardError(
            403,
            "human_cannot_apply",
            "a human cannot use the agent structure interface.",
        )
    if turn["agent_name"] != author.name:
        raise BoardError(
            403,
            "turn_owned_by_other_agent",
            f"this turn is owned by {turn['agent_name']}.",
        )


def handoff(board_id: str, version: int, author: Author) -> dict:
    _human(author)
    with _transaction(write=True) as db:
        row = _board(db, board_id)
        _require_version(db, row, version)
        if _open_turn(db, board_id) is not None:
            raise BoardError(
                409,
                "turn_conflict",
                "this board already has an open agent turn.",
                _summary(row, _open_turn(db, board_id)),
            )
        turn_id, next_version, now = uuid4().hex, version + 1, _now(row["updated_at"])
        _insert(
            db,
            "board_turns",
            {
                "id": turn_id,
                "board_id": board_id,
                "state": "waiting",
                "agent_name": None,
                "base_version": version,
                "base_structure_json": row["structure_json"],
                "base_layout_json": row["layout_json"],
                "last_version": next_version,
                "finished_version": None,
                "summary": "",
                "created_at": now,
                "claimed_at": None,
                "finished_at": None,
                "undone_at": None,
            },
        )
        db.execute(
            "UPDATE boards SET version=?,updated_at=?,updated_by=?,updated_login=? WHERE id=?",
            (next_version, now, author.name, author.login, board_id),
        )
        _record(db, board_id, next_version, "agent_handoff", author, now)
        snapshot = _document(db, _board(db, board_id))
    return _project_document(snapshot)


def _named_turn(db: sqlite3.Connection, board_id: str, turn_id: str) -> sqlite3.Row:
    row = db.execute(
        "SELECT * FROM board_turns WHERE id=? AND board_id=?", (turn_id, board_id)
    ).fetchone()
    if row is None:
        raise BoardError(404, "turn_not_found", f"turn {turn_id} was not found.")
    return row


def claim(board_id: str, turn_id: str, version: int, author: Author) -> dict:
    if author.kind != "agent":
        raise BoardError(
            403, "human_cannot_apply", "an agent identity is required to claim a turn."
        )
    with _transaction(write=True) as db:
        row = _board(db, board_id)
        _require_version(db, row, version)
        turn = _named_turn(db, board_id, turn_id)
        if turn["state"] != "waiting":
            raise BoardError(
                409,
                "turn_conflict",
                "only a waiting turn can be claimed.",
                _summary(row, _open_turn(db, board_id)),
            )
        next_version, now = version + 1, _now(row["updated_at"])
        db.execute(
            "UPDATE board_turns SET state='active',agent_name=?,last_version=?,claimed_at=? WHERE id=?",
            (author.name, next_version, now, turn_id),
        )
        db.execute(
            "UPDATE boards SET version=?,updated_at=?,updated_by=?,updated_login=? WHERE id=?",
            (next_version, now, author.name, author.login, board_id),
        )
        _record(db, board_id, next_version, "agent_claimed", author, now)
        snapshot = _document(db, _board(db, board_id))
    return _project_document(snapshot)


def apply_structure(
    board_id: str,
    version: int,
    turn_id: str,
    structure_text: str,
    summary: str,
    author: Author,
) -> dict:
    with _transaction() as db:
        initial = _board(db, board_id)
        _require_version(db, initial, version)
        initial_turn = _named_turn(db, board_id, turn_id)
        if initial_turn["state"] != "active":
            raise BoardError(
                409,
                "turn_conflict",
                "the requested turn is not active.",
                _summary(initial, _open_turn(db, board_id)),
            )
        _agent(initial_turn, author)
    document = parse(structure_text)
    elements = json.loads(initial["human_scene_json"])
    prior = json.loads(initial["layout_json"]).get("anchor")
    layout = local_layout(board_id, document, elements, prior)
    _combined_extent(elements, layout)
    if layout["items"]:
        render_png(elements + layout["elements"], check_candidate=True)
    with _transaction(write=True) as db:
        row = _board(db, board_id)
        _require_version(db, row, version)
        turn = _named_turn(db, board_id, turn_id)
        if turn["state"] != "active" or _open_turn(db, board_id)["id"] != turn_id:
            raise BoardError(
                409,
                "turn_conflict",
                "the requested turn is not active.",
                _summary(row, _open_turn(db, board_id)),
            )
        _agent(turn, author)
        next_version, now = version + 1, _now(row["updated_at"])
        db.execute(
            "UPDATE boards SET version=?,structure_json=?,layout_json=?,updated_at=?,updated_by=?,updated_login=? WHERE id=? AND version=?",
            (
                next_version,
                _json(document),
                _json(layout),
                now,
                author.name,
                author.login,
                board_id,
                version,
            ),
        )
        db.execute(
            "UPDATE board_turns SET last_version=?,summary=? WHERE id=?",
            (next_version, summary, turn_id),
        )
        _record(
            db,
            board_id,
            next_version,
            "agent_applied",
            author,
            now,
            summary=summary,
        )
        result = _document(db, _board(db, board_id))
        result["structure_text"] = emit(document)
        return result


def finish(
    board_id: str, turn_id: str, version: int, summary: str, author: Author
) -> dict:
    with _transaction(write=True) as db:
        row = _board(db, board_id)
        _require_version(db, row, version)
        turn = _named_turn(db, board_id, turn_id)
        if turn["state"] != "active":
            raise BoardError(
                409,
                "turn_conflict",
                "only an active turn can finish.",
                _summary(row, _open_turn(db, board_id)),
            )
        _agent(turn, author)
        next_version, now = version + 1, _now(row["updated_at"])
        db.execute(
            "UPDATE board_turns SET state='finished',last_version=?,finished_version=?,summary=?,finished_at=? WHERE id=?",
            (next_version, next_version, summary, now, turn_id),
        )
        db.execute(
            "UPDATE boards SET version=?,updated_at=?,updated_by=?,updated_login=? WHERE id=?",
            (next_version, now, author.name, author.login, board_id),
        )
        _record(
            db,
            board_id,
            next_version,
            "agent_finished",
            author,
            now,
            event_turn_id=turn_id,
            summary=summary,
        )
        snapshot = _document(db, _board(db, board_id))
    return _project_document(snapshot)


def take_back(board_id: str, turn_id: str, version: int, author: Author) -> dict:
    _human(author)
    with _transaction(write=True) as db:
        row = _board(db, board_id)
        _require_version(db, row, version)
        turn = _named_turn(db, board_id, turn_id)
        if turn["state"] not in {"waiting", "active"}:
            raise BoardError(
                409,
                "turn_conflict",
                "only an open turn can be taken back.",
                _summary(row, _open_turn(db, board_id)),
            )
        next_version, now = version + 1, _now(row["updated_at"])
        db.execute(
            "UPDATE board_turns SET state='taken_back',last_version=?,undone_at=? WHERE id=?",
            (next_version, now, turn_id),
        )
        db.execute(
            "UPDATE boards SET version=?,structure_json=?,layout_json=?,updated_at=?,updated_by=?,updated_login=? WHERE id=?",
            (
                next_version,
                turn["base_structure_json"],
                turn["base_layout_json"],
                now,
                author.name,
                author.login,
                board_id,
            ),
        )
        _record(
            db,
            board_id,
            next_version,
            "agent_taken_back",
            author,
            now,
            event_turn_id=turn_id,
        )
        snapshot = _document(db, _board(db, board_id))
    return _project_document(snapshot)


def undo(board_id: str, turn_id: str, version: int, author: Author) -> dict:
    _human(author)
    with _transaction(write=True) as db:
        row = _board(db, board_id)
        _require_version(db, row, version)
        turn = _named_turn(db, board_id, turn_id)
        newest = db.execute(
            "SELECT id FROM board_turns WHERE board_id=? AND state='finished' ORDER BY finished_at DESC,id DESC LIMIT 1",
            (board_id,),
        ).fetchone()
        if (
            turn["state"] != "finished"
            or newest is None
            or newest["id"] != turn_id
            or turn["finished_version"] != version
        ):
            raise BoardError(
                409,
                "undo_unavailable",
                "only the latest finished turn can be undone before newer work.",
                _summary(row, _open_turn(db, board_id)),
            )
        next_version, now = version + 1, _now(row["updated_at"])
        db.execute(
            "UPDATE board_turns SET state='undone',last_version=?,undone_at=? WHERE id=?",
            (next_version, now, turn_id),
        )
        db.execute(
            "UPDATE boards SET version=?,structure_json=?,layout_json=?,updated_at=?,updated_by=?,updated_login=? WHERE id=?",
            (
                next_version,
                turn["base_structure_json"],
                turn["base_layout_json"],
                now,
                author.name,
                author.login,
                board_id,
            ),
        )
        _record(
            db,
            board_id,
            next_version,
            "agent_undone",
            author,
            now,
            event_turn_id=turn_id,
        )
        snapshot = _document(db, _board(db, board_id))
    return _project_document(snapshot)


def _semantic_changes(base: dict, current: dict) -> list[dict[str, str]]:
    before = {item["id"]: item for item in base["items"]}
    after = {item["id"]: item for item in current["items"]}
    return [
        {
            "id": item_id,
            "status": (
                "added"
                if item_id not in before
                else "removed"
                if item_id not in after
                else "changed"
            ),
        }
        for item_id in sorted(before.keys() | after.keys())
        if before.get(item_id) != after.get(item_id)
    ]


def history(board_id: str, limit: int, before: int | None) -> dict:
    with _transaction() as db:
        board = _board(db, board_id)
        clause, values = (
            ("AND id < ?", (board_id, before, limit))
            if before is not None
            else ("", (board_id, limit))
        )
        rows = db.execute(
            f"SELECT id,version,kind,turn_id,actor_kind,actor_name,summary,occurred_at FROM board_events WHERE board_id=? {clause} ORDER BY id DESC LIMIT ?",
            values,
        ).fetchall()
        turn_ids = {row["turn_id"] for row in rows if row["turn_id"]}
        notable = db.execute(
            "SELECT id FROM board_turns WHERE board_id=? AND (state IN ('waiting','active') OR finished_at=(SELECT max(finished_at) FROM board_turns WHERE board_id=? AND finished_at IS NOT NULL))",
            (board_id, board_id),
        ).fetchall()
        notable_ids = {row["id"] for row in notable}
        turn_ids.update(notable_ids)
        turns = []
        if turn_ids:
            placeholders = ",".join("?" for _ in turn_ids)
            turn_rows = db.execute(
                f"SELECT id,state,agent_name,base_version,base_structure_json,last_version,finished_version,summary,created_at,claimed_at,finished_at,undone_at FROM board_turns WHERE id IN ({placeholders}) ORDER BY created_at DESC,id DESC",
                tuple(turn_ids),
            ).fetchall()
            current_structure = json.loads(board["structure_json"])
            open_turn = next(
                (turn for turn in turn_rows if turn["state"] in {"waiting", "active"}),
                None,
            )
            finished_lineage_current = (
                open_turn is None
                or json.loads(open_turn["base_structure_json"]) == current_structure
            )
            for turn in turn_rows:
                value = dict(turn)
                value["turn_id"] = value.pop("id")
                value["agent"] = value.pop("agent_name")
                base_structure = json.loads(value.pop("base_structure_json"))
                value["can_take_back"] = (
                    turn["state"] in {"waiting", "active"}
                    and board["version"] == turn["last_version"]
                )
                value["can_undo"] = (
                    turn["state"] == "finished"
                    and board["version"] == turn["finished_version"]
                )
                value["apply_count"] = db.execute(
                    "SELECT count(*) FROM board_events WHERE board_id=? AND turn_id=? AND kind='agent_applied'",
                    (board_id, turn["id"]),
                ).fetchone()[0]
                live_review = turn["id"] in notable_ids and (
                    turn["state"] in {"waiting", "active"}
                    or (turn["state"] == "finished" and finished_lineage_current)
                )
                value["changes"] = (
                    _semantic_changes(base_structure, current_structure)
                    if live_review
                    else None
                )
                value["undo_unavailable_reason"] = (
                    "newer work exists; this turn can no longer be undone."
                    if turn["id"] in notable_ids
                    and turn["state"] == "finished"
                    and not value["can_undo"]
                    else None
                )
                turns.append(value)
        return {
            "items": [dict(row) for row in rows],
            "turns": turns,
            "next_before": rows[-1]["id"] if len(rows) == limit else None,
        }


# V2 is entered only by collaboration and explicit migration. Slice 3 removes
# the v1 repositories above, not these shared transaction primitives.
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
  updated_login TEXT
);
CREATE TABLE board_elements (
  board_id TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
  element_id TEXT NOT NULL,
  revision INTEGER NOT NULL CHECK (revision > 0),
  element_json TEXT,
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


def operation_rows(db: sqlite3.Connection, board_id: str, after: int, limit: int):
    return db.execute(
        "SELECT * FROM board_operations WHERE board_id = ? AND cursor > ? ORDER BY cursor LIMIT ?",
        (board_id, after, limit),
    ).fetchall()


def append_operation(
    db, board, actor, summary, forward, inverse, revisions, closure_ids
):
    board_id = board["id"]
    revision, now, operation_id = (
        board["revision"] + 1,
        _now(board["updated_at"]),
        uuid4().hex,
    )
    for identifier, element in forward.items():
        db.execute(
            """INSERT INTO board_elements (board_id, element_id, revision, element_json,
                   actor_kind, actor_name, actor_login, updated_at) VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(board_id, element_id) DO UPDATE SET revision=excluded.revision,
                   element_json=excluded.element_json, actor_kind=excluded.actor_kind,
                   actor_name=excluded.actor_name, actor_login=excluded.actor_login,
                   updated_at=excluded.updated_at""",
            (
                board_id,
                identifier,
                revisions[identifier],
                _json(element) if element is not None else None,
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
            "forward_json": _json(forward),
            "inverse_json": _json(inverse),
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
