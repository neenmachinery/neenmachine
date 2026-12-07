import json
import sqlite3
from contextlib import closing
from datetime import datetime

from nm_core.db import connect, transaction

from .model import KINDS, Event, utc_timestamp


def initialize() -> None:
    with closing(connect("activity")) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY,
                source TEXT NOT NULL,
                kind TEXT NOT NULL,
                title TEXT NOT NULL,
                url TEXT,
                scope TEXT,
                actor TEXT,
                occurred_at TEXT NOT NULL,
                external_id TEXT NOT NULL,
                extra TEXT NOT NULL,
                UNIQUE (source, external_id)
            );
            CREATE INDEX IF NOT EXISTS events_timeline ON events (occurred_at, id);
            CREATE INDEX IF NOT EXISTS events_kind_timeline
                ON events (source, kind, occurred_at, id);
            CREATE TABLE IF NOT EXISTS source_state (
                name TEXT PRIMARY KEY,
                cursor TEXT,
                last_polled_at TEXT,
                last_success_at TEXT,
                status TEXT NOT NULL,
                error TEXT
            );
            CREATE TABLE IF NOT EXISTS pr_titles (
                repo TEXT NOT NULL,
                number INTEGER NOT NULL,
                title TEXT NOT NULL,
                PRIMARY KEY (repo, number)
            );
        """)
        db.executemany(
            "INSERT INTO source_state (name, status) VALUES (?, ?) ON CONFLICT(name) DO NOTHING",
            [
                (name, "not_configured" if name == "linear" else "never")
                for name in KINDS
            ],
        )


def upsert_events(db: sqlite3.Connection, events: list[Event]) -> None:
    db.executemany(
        """
        INSERT INTO events (source, kind, title, url, scope, actor, occurred_at, external_id, extra)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(source, external_id) DO NOTHING
        """,
        [
            (
                e.source,
                e.kind,
                e.title,
                e.url,
                e.scope,
                e.actor,
                utc_timestamp(datetime.fromisoformat(e.occurred_at)),
                e.external_id,
                json.dumps(e.extra, separators=(",", ":"), allow_nan=False),
            )
            for e in events
        ],
    )


def external_ids(source: str, kind: str, limit: int) -> list[str]:
    """The newest stored external ids of one event kind."""
    with closing(connect("activity")) as db, transaction(db):
        rows = db.execute(
            """
            SELECT external_id FROM events WHERE source = ? AND kind = ?
            ORDER BY occurred_at DESC, id DESC LIMIT ?
            """,
            (source, kind, limit),
        ).fetchall()
    return [row[0] for row in rows]


def external_id(event_id: int) -> str | None:
    with closing(connect("activity")) as db, transaction(db):
        row = db.execute(
            "SELECT external_id FROM events WHERE id = ?", (event_id,)
        ).fetchone()
    return row[0] if row is not None else None


def delete_events(source: str, external_ids: list[str]) -> None:
    with closing(connect("activity")) as db, transaction(db, write=True):
        db.executemany(
            "DELETE FROM events WHERE source = ? AND external_id = ?",
            [(source, external_id) for external_id in external_ids],
        )


EVENT_COLUMNS = "id, source, kind, title, url, scope, actor, occurred_at"


def get_event(event_id: int) -> dict | None:
    with closing(connect("activity")) as db, transaction(db):
        row = db.execute(
            f"SELECT {EVENT_COLUMNS} FROM events WHERE id = ?", (event_id,)
        ).fetchone()
    return dict(row) if row is not None else None


def list_events(
    *,
    source: str | None,
    kinds: set[str],
    q: str | None,
    before: int | None,
    limit: int,
) -> dict:
    filters, params = [], []
    with closing(connect("activity")) as db, transaction(db):
        if source:
            filters.append("source = ?")
            params.append(source)
        if kinds:
            placeholders = ",".join("?" for _ in kinds)
            filters.append(f"kind IN ({placeholders})")
            params.extend(kinds)
        if q:
            db.create_function("casefold", 1, str.casefold, deterministic=True)
            filters.append("instr(casefold(title), ?) > 0")
            params.append(q.casefold())
        if before is not None:
            filters.append(
                "(occurred_at, id) < (SELECT occurred_at, id FROM events WHERE id = ?)"
            )
            params.append(before)
        where = "WHERE " + " AND ".join(filters) if filters else ""
        rows = db.execute(
            f"""
            SELECT {EVENT_COLUMNS}
            FROM events {where} ORDER BY occurred_at DESC, id DESC LIMIT ?
            """,
            (*params, limit + 1),
        ).fetchall()
    return {
        "events": [dict(row) for row in rows[:limit]],
        "next": str(rows[limit - 1]["id"]) if len(rows) > limit else None,
    }


def list_sources() -> dict:
    with closing(connect("activity")) as db, transaction(db):
        rows = db.execute(
            "SELECT name, status, last_polled_at, last_success_at, error FROM source_state ORDER BY name"
        ).fetchall()
    return {"sources": [dict(row) for row in rows], "kinds": KINDS}
