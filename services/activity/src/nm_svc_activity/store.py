import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

from nm_core.db import connect, transaction

from .model import KINDS, Event, utc_timestamp

# Ids are an insertion sequence a watcher cursors through: AUTOINCREMENT never
# reuses the id of a deleted newest row. `received_at` is the ingest time (NULL for
# rows stored before it existed or by older code).
EVENTS_TABLE = """
    CREATE TABLE {name} (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT NOT NULL,
        kind TEXT NOT NULL,
        title TEXT NOT NULL,
        url TEXT,
        scope TEXT,
        actor TEXT,
        occurred_at TEXT NOT NULL,
        external_id TEXT NOT NULL,
        extra TEXT NOT NULL,
        received_at TEXT,
        UNIQUE (source, external_id)
    )
"""
EVENTS_INDEXES = """
    CREATE INDEX IF NOT EXISTS events_timeline ON events (occurred_at, id);
    CREATE INDEX IF NOT EXISTS events_kind_timeline
        ON events (source, kind, occurred_at, id);
"""
_OLD_COLUMNS = (
    "id, source, kind, title, url, scope, actor, occurred_at, external_id, extra"
)


def _migrate_events(db: sqlite3.Connection) -> None:
    """Create `events`, or rebuild a pre-AUTOINCREMENT table once with the same ids."""
    row = db.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'events'"
    ).fetchone()
    if row is None:
        db.execute(EVENTS_TABLE.format(name="events"))
    elif "AUTOINCREMENT" not in row[0].upper():
        db.execute("DROP TABLE IF EXISTS events_rebuild")
        db.execute(EVENTS_TABLE.format(name="events_rebuild"))
        db.execute(
            f"INSERT INTO events_rebuild ({_OLD_COLUMNS}) SELECT {_OLD_COLUMNS} FROM events"
        )
        db.execute("DROP TABLE events")
        db.execute("ALTER TABLE events_rebuild RENAME TO events")
    for statement in EVENTS_INDEXES.split(";"):
        if statement.strip():
            db.execute(statement)


def initialize() -> None:
    with closing(connect("activity")) as db:
        with transaction(db, write=True):
            _migrate_events(db)
        with db:
            db.executescript("""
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


_INSERT = """
    INSERT INTO events (
        source, kind, title, url, scope, actor, occurred_at, external_id, extra, received_at
    )
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(source, external_id) DO NOTHING
"""


def _row(e: Event, received_at: str) -> tuple:
    return (
        e.source,
        e.kind,
        e.title,
        e.url,
        e.scope,
        e.actor,
        utc_timestamp(datetime.fromisoformat(e.occurred_at)),
        e.external_id,
        json.dumps(e.extra, separators=(",", ":"), allow_nan=False),
        received_at,
    )


def upsert_events(db: sqlite3.Connection, events: list[Event]) -> None:
    received_at = utc_timestamp(datetime.now(UTC))
    db.executemany(_INSERT, [_row(e, received_at) for e in events])


def ingest_event(event: Event) -> tuple[int, bool]:
    """Store one event unless its (source, external_id) exists: (its id, created).

    Check before INSERT inside the write transaction so duplicate ingests do not
    advance SQLite's AUTOINCREMENT sequence and create false watcher cursor gaps.
    """
    with closing(connect("activity")) as db, transaction(db, write=True):
        existing = db.execute(
            "SELECT id FROM events WHERE source = ? AND external_id = ?",
            (event.source, event.external_id),
        ).fetchone()
        if existing is not None:
            return existing[0], False
        row = db.execute(
            _INSERT + " RETURNING id", _row(event, utc_timestamp(datetime.now(UTC)))
        ).fetchone()
        return row[0], True


# Retention: rows older than this go, except each source's newest KEEP_PER_SOURCE.
RETENTION = timedelta(days=90)
KEEP_PER_SOURCE = 1000


def retention_cutoff() -> str:
    return utc_timestamp(datetime.now(UTC) - RETENTION)


def prune_events() -> None:
    cutoff = retention_cutoff()
    with closing(connect("activity")) as db, transaction(db, write=True):
        db.execute(
            """
            DELETE FROM events WHERE occurred_at < ? AND id NOT IN (
                SELECT id FROM (
                    SELECT id, row_number() OVER (
                        PARTITION BY source ORDER BY occurred_at DESC, id DESC
                    ) AS rank FROM events
                ) WHERE rank <= ?
            )
            """,
            (cutoff, KEEP_PER_SOURCE),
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
            f"SELECT {EVENT_COLUMNS}, external_id, extra FROM events WHERE id = ?",
            (event_id,),
        ).fetchone()
    return dict(row, extra=json.loads(row["extra"])) if row is not None else None


def list_events(
    *,
    source: str | None,
    kinds: set[str],
    q: str | None,
    before: int | None,
    limit: int,
    after: int | None = None,
) -> dict:
    """Newest first from `before`, or, with `after`, the stream in ascending id
    order (ids above `after`) with each event's `external_id`, `extra`, and
    `received_at`."""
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
        if after is not None:
            filters.append("id > ?")
            params.append(after)
            columns = f"{EVENT_COLUMNS}, external_id, extra, received_at"
            order = "id"
        else:
            columns, order = EVENT_COLUMNS, "occurred_at DESC, id DESC"
        where = "WHERE " + " AND ".join(filters) if filters else ""
        rows = db.execute(
            f"SELECT {columns} FROM events {where} ORDER BY {order} LIMIT ?",
            (*params, limit + 1),
        ).fetchall()
    events = [dict(row) for row in rows[:limit]]
    if after is not None:
        for event in events:
            event["extra"] = json.loads(event["extra"])
    return {
        "events": events,
        "next": str(rows[limit - 1]["id"]) if len(rows) > limit else None,
    }


def list_sources() -> dict:
    with closing(connect("activity")) as db, transaction(db):
        rows = db.execute(
            "SELECT name, status, last_polled_at, last_success_at, error FROM source_state ORDER BY name"
        ).fetchall()
    return {"sources": [dict(row) for row in rows], "kinds": KINDS}
