"""Staged startup cutover from the exact legacy board schema."""

import json
import re
import sqlite3
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from typing import Literal, NamedTuple, TypedDict

from nm_core import runs
from nm_core.db import transaction

from . import storage
from .layout import canonical_ids, compose_context, materialize_cluster
from .model import BoardError
from .render import render_png
from .scene import canonical_scene

_V1_SCHEMA = """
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

_STAGE = "v2_stage_"
_V1_TABLES = ("boards", "board_turns", "board_events", "board_changes")
_STAGE_SCHEMA = re.sub(
    r"\b(?:boards|board_elements|board_operations)\b",
    lambda m: _STAGE + m[0],
    storage.ELEMENT_SCHEMA,
)

ORPHAN_HISTORY_TABLES: tuple[Literal["board_changes", "board_events"], ...] = (
    "board_changes",
    "board_events",
)
ORPHAN_HISTORY_LIMIT = 50


class OrphanHistory(TypedDict):
    table: Literal["board_changes", "board_events"]
    id: int
    board_id: str


def _run(db, schema):
    for statement in schema.split(";"):
        if statement.strip():
            db.execute(statement)


def _schema(db):
    return {
        (kind, name, table, re.sub(r'"(\w+)"', r"\1", sql) if sql else None)
        for kind, name, table, sql in db.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"
        )
        # nm_core scheduler receipts live in every service db; they are not board schema.
        if name not in runs.SCHEMA_OBJECTS
    }


class KnownSchemas(NamedTuple):
    v1: set[tuple[str, str, str, str | None]]
    staging: set[tuple[str, str, str, str | None]]
    v2: set[tuple[str, str, str, str | None]]
    v3: set[tuple[str, str, str, str | None]]
    v4: set[tuple[str, str, str, str | None]]


@lru_cache(maxsize=1)
def _known() -> KnownSchemas:
    with closing(sqlite3.connect(":memory:")) as db:
        _run(db, _V1_SCHEMA)
        v1 = _schema(db)
        _run(db, _STAGE_SCHEMA)
        staging = _schema(db)
    with closing(sqlite3.connect(":memory:")) as db:
        _run(db, storage.ELEMENT_SCHEMA)
        v2 = _schema(db)
        _run(db, storage.TRASH_SCHEMA)
        v3 = _schema(db)
        _run(db, storage.ACTIVITY_SCHEMA)
        v4 = _schema(db)
        return KnownSchemas(v1, staging, v2, v3, v4)


def _install(db):
    for table in reversed(_V1_TABLES):
        db.execute(f"DROP TABLE {table}")
    for table in storage.ELEMENT_TABLES:
        db.execute(f"ALTER TABLE {_STAGE}{table} RENAME TO {table}")


def _semantic(document):
    if document["format"] != "board/v1":
        raise _failed("unknown stored semantic format")
    items = []
    for item in document["items"]:
        kind = item["kind"]
        if kind in ("group", "connection"):
            items.append(item)
            continue
        result = {
            "kind": kind,
            "id": item["id"],
            "text": item["text"] if kind == "text" else item["label"],
        }
        if item["parent"] != "root":
            result["parent"] = item["parent"]
        if kind == "container":
            result.update(
                pattern="flow" if item["direction"] == "right" else "stack",
                horizontal=item["direction"] == "right",
            )
        elif kind == "node":
            result["shape"] = {"box": "rectangle", "database": "rectangle"}.get(
                item["shape"], item["shape"]
            )
        items.append(result)
    return items


class MigrationError(BoardError):
    """A startup failure with a fixed, data-free diagnostic."""


def _failed(detail):
    return MigrationError(503, "board_migration_failed", detail)


def _retain_legacy_intent(elements, items):
    by_id = {item["id"]: item for item in items}
    for element in elements:
        metadata = element["customData"]["board"]
        ident = metadata["semanticId"]
        if metadata["part"] == "node":
            metadata["legacyShape"] = by_id[ident]["shape"]
        if metadata["part"] == "container":
            metadata["legacyDirection"] = by_id[ident]["direction"]


def _convert(row):
    human, _ = canonical_scene(json.loads(row["human_scene_json"]))
    document = json.loads(row["structure_json"])
    items = _semantic(document)
    generated = []
    if items:
        anchor = json.loads(row["layout_json"]).get("anchor")
        request = {
            "id": f"m_{row['id']}",
            "items": items,
            "pattern": "flow"
            if any(i["kind"] == "connection" for i in items)
            else "cluster",
        }
        context = compose_context(human)
        if anchor:
            # Later human saves need not leave a collision-free space beside the last shape.
            context["origin"] = [anchor["x"], anchor["y"]]
        result = materialize_cluster(request, context)
        ids = {e["customData"]["board"]["semanticId"] for e in result["elements"]}
        if ids != {item["id"] for item in items if item["kind"] != "group"}:
            raise _failed("compositor lost semantic content")
        generated = canonical_ids(result["elements"], row["id"], request, human)
        _retain_legacy_intent(generated, document["items"])
    scene, _ = canonical_scene([*human, *generated])
    # Even at 6 JSON bytes per scalar, the v1 limits (50 groups, 48-byte IDs,
    # 500-scalar labels) fit the 256 KiB structure budget: 1 + 50*(48+6+500*6).
    facts = {
        item["id"]: item["label"]
        for item in document["items"]
        if item["kind"] == "group"
    }
    return scene, len(human), storage._json(dict(sorted(facts.items())))


def _stage(db, boards, events, open_turns, scenes):
    for table in reversed(storage.ELEMENT_TABLES):
        db.execute(f"DROP TABLE IF EXISTS {_STAGE}{table}")
    _run(db, _STAGE_SCHEMA)
    for row in boards:
        board_id = row["id"]
        elements, human_count, facts = scenes[board_id]
        storage._insert(
            db,
            _STAGE + "boards",
            {
                **{
                    key: row[key]
                    for key in (
                        "id",
                        "title",
                        "created_at",
                        "updated_at",
                        "created_by",
                        "created_login",
                        "updated_by",
                        "updated_login",
                    )
                },
                "revision": row["version"],
                "legacy_group_facts_json": facts,
            },
        )
        for index, element in enumerate(elements):
            storage._insert(
                db,
                _STAGE + "board_elements",
                {
                    "board_id": board_id,
                    "element_id": element["id"],
                    "revision": row["version"],
                    "element_json": storage._json(element),
                    "cluster_id": None if index < human_count else f"m_{board_id}",
                    "actor_kind": "human" if index < human_count else "agent",
                    "actor_name": row["updated_by"],
                    "actor_login": row["updated_login"],
                    "updated_at": row["updated_at"],
                },
            )
    for event in events:
        storage._insert(
            db,
            _STAGE + "board_operations",
            {
                "id": f"v1_event_{event['id']}",
                "board_id": event["board_id"],
                "board_revision": event["version"],
                "actor_kind": event["actor_kind"],
                "actor_name": event["actor_name"],
                "actor_login": event["actor_login"],
                "summary": event["summary"] or event["kind"].replace("_", " "),
                "occurred_at": event["occurred_at"],
                "forward_json": storage._json(storage.operation_fact({}, [])),
                "inverse_json": None,
                "revisions_json": "{}",
                "closure_json": "{}",
            },
        )
    for turn in open_turns:
        storage._insert(
            db,
            _STAGE + "board_operations",
            {
                "id": f"v1_upgrade_{turn['id']}",
                "board_id": turn["board_id"],
                "board_revision": turn["version"],
                "actor_kind": "system",
                "actor_name": "board migration",
                "actor_login": None,
                "summary": "collaboration model upgraded",
                "occurred_at": turn["updated_at"],
                "forward_json": storage._json(storage.operation_fact({}, [])),
                "inverse_json": None,
                "revisions_json": "{}",
                "closure_json": "{}",
            },
        )


def _validate_staged(db, scenes, history_count):
    counts = [
        db.execute(f"SELECT count(*) FROM {_STAGE}{table}").fetchone()[0]
        for table in storage.ELEMENT_TABLES
    ]
    if counts != [
        len(scenes),
        sum(len(s) for s, _, _ in scenes.values()),
        history_count,
    ]:
        raise _failed("staged row counts do not match")
    for board_id, (expected, _, facts) in scenes.items():
        stored = db.execute(
            f"SELECT legacy_group_facts_json FROM {_STAGE}boards WHERE id=?",
            (board_id,),
        ).fetchone()
        if stored["legacy_group_facts_json"] != facts:
            raise _failed("staged legacy group facts do not match")
        scene, _ = canonical_scene(
            [
                json.loads(row[0])
                for row in db.execute(
                    f"SELECT element_json FROM {_STAGE}board_elements WHERE board_id=? ORDER BY rowid",
                    (board_id,),
                )
            ]
        )
        if scene != expected:
            raise _failed("staged elements do not match")
        png, _ = render_png(scene)
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            raise _failed("staged board did not render a PNG")


def _orphan_history(db) -> list[OrphanHistory]:
    # Both legacy tables declare a public INTEGER PRIMARY KEY named id.
    cleanup: list[OrphanHistory] = []
    for table in ORPHAN_HISTORY_TABLES:
        for ident, board_id in db.execute(
            f"""SELECT h.id,h.board_id FROM {table} h
            WHERE NOT EXISTS (SELECT 1 FROM boards b WHERE b.id=h.board_id)
            ORDER BY h.id LIMIT ?""",
            (ORPHAN_HISTORY_LIMIT + 1 - len(cleanup),),
        ):
            cleanup.append({"table": table, "id": ident, "board_id": board_id})
        if len(cleanup) > ORPHAN_HISTORY_LIMIT:
            raise _failed("orphan_history_limit")
    return cleanup


def _check_foreign_keys(db):
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise _failed("foreign_keys")


def _install_v3(db, v3):
    """The v2->v3 step: add trash exactly as storage.TRASH_SCHEMA, never a rewritten table."""
    _run(db, storage.TRASH_SCHEMA)
    if _schema(db) != v3:
        raise _failed("installed schema did not match v3")
    _verify_integrity(db)


def _install_v4(db, v4):
    """The v3->v4 step: add activity_events exactly as storage.ACTIVITY_SCHEMA, never touching existing tables."""
    _run(db, storage.ACTIVITY_SCHEMA)
    if _schema(db) != v4:
        raise _failed("installed schema did not match v4")
    _verify_integrity(db)


def _verify_integrity(db):
    if [row[0] for row in db.execute("PRAGMA integrity_check")] != ["ok"]:
        raise _failed("integrity_check")
    _check_foreign_keys(db)


def migrate(*, database: Path | None = None) -> list[OrphanHistory]:
    """Install the canonical schema and return the orphan keys removed by this run."""
    v1, staged, v2, v3, v4 = _known()
    with closing(storage._connection(database)) as db:
        with transaction(db):
            token = db.execute("PRAGMA data_version").fetchone()[0]
            schema = _schema(db)
            if schema == v4:
                _verify_integrity(db)
                return []
            if schema not in (set(), v1, staged, v2, v3):
                raise _failed("unrecognized board database schema")
            if schema and schema not in (v2, v3):
                # Reject the cap before writing even the separately committed staging tables.
                _orphan_history(db)
                boards = db.execute("SELECT * FROM boards ORDER BY id").fetchall()
                events = db.execute("""SELECT e.* FROM board_events e
                    JOIN boards b ON b.id=e.board_id ORDER BY e.id""").fetchall()
                turns = db.execute("""SELECT t.id,t.board_id,b.version,b.updated_at FROM board_turns t
                    JOIN boards b ON b.id=t.board_id WHERE t.state IN ('waiting','active') ORDER BY t.id""").fetchall()

        def recheck():
            if db.execute("PRAGMA data_version").fetchone()[0] != token:
                raise _failed("board database changed during migration")

        if schema in (set(), v2, v3):
            with transaction(db, write=True):
                recheck()
                if not schema:
                    _run(db, storage.ELEMENT_SCHEMA)
                if schema != v3:
                    _install_v3(db, v3)
                _install_v4(db, v4)
            return []
        scenes = {row["id"]: _convert(row) for row in boards}
        with transaction(db, write=True):
            recheck()
            _stage(db, boards, events, turns, scenes)
        _validate_staged(db, scenes, len(events) + len(turns))
        with transaction(db, write=True):
            recheck()
            cleanup = _orphan_history(db)
            for entry in cleanup:
                db.execute(f"DELETE FROM {entry['table']} WHERE id=?", (entry["id"],))
            # Check remaining legacy relationships before dropping any legacy table.
            _check_foreign_keys(db)
            _install(db)
            _install_v3(db, v3)
            _install_v4(db, v4)
        return cleanup
