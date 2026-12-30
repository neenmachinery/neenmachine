import asyncio
import json
import sqlite3
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta

from nm_core.db import connect, transaction
from nm_core.redaction import REDACTED, redact_secrets

from .model import EXTRA_KEYS, INGEST_KINDS, KINDS, Event, utc_timestamp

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
                CREATE TABLE IF NOT EXISTS webhook_receipts (
                    delivery_id TEXT PRIMARY KEY,
                    received_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS webhook_receipts_received
                    ON webhook_receipts (received_at);
                CREATE TABLE IF NOT EXISTS pr_titles (
                    repo TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    merge_sha TEXT,
                    author TEXT,
                    PRIMARY KEY (repo, number)
                );
            """)
            # Additive: older code writes title only and leaves these null.
            columns = {row[1] for row in db.execute("PRAGMA table_info(pr_titles)")}
            for column in ("merge_sha", "author", "closed_at"):
                if column not in columns:
                    db.execute(f"ALTER TABLE pr_titles ADD COLUMN {column} TEXT")
            db.executemany(
                "INSERT INTO source_state (name, status) VALUES (?, ?) ON CONFLICT(name) DO NOTHING",
                [
                    (name, "not_configured" if name in ("linear", "slack") else "never")
                    for name in KINDS
                ],
            )


_INSERT = """
    INSERT INTO events (
        source, kind, title, url, scope, actor, occurred_at, external_id, extra, received_at
    )
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(source, external_id) DO NOTHING
"""


def _clean(text: str | None) -> str | None:
    return None if text is None else redact_secrets(text)


def _clean_extra(extra: dict) -> dict:
    """Each string value with its secrets redacted, whole under a secret-named key
    (`api_key`, `password`, ...); a key that is itself a secret goes."""
    clean = {}
    for key, value in extra.items():
        if redact_secrets(key) != key:
            continue
        if isinstance(value, str):
            named = redact_secrets(f"{key}=x") != f"{key}=x"
            value = REDACTED if named else redact_secrets(value)
        clean[key] = value
    return clean


def _row(e: Event, received_at: str) -> tuple:
    """The stored row: every text the event carries, from any writer (webhook,
    poll, ingest), passes `redact_secrets` here, the one place it is checked."""
    return (
        e.source,
        e.kind,
        _clean(e.title),
        _clean(e.url),
        _clean(e.scope),
        e.actor,
        utc_timestamp(datetime.fromisoformat(e.occurred_at)),
        redact_secrets(e.external_id),
        json.dumps(_clean_extra(e.extra), separators=(",", ":"), allow_nan=False),
        received_at,
    )


# Check before insert: a conflicting INSERT still advances the AUTOINCREMENT sequence,
# and a burned id looks like a gap to a watcher cursor. A SELECT that yields no row
# assigns no id.
_INSERT_NEW = """
    INSERT INTO events (
        source, kind, title, url, scope, actor, occurred_at, external_id, extra, received_at
    )
    SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
    WHERE NOT EXISTS (SELECT 1 FROM events WHERE source = ?1 AND external_id = ?8)
"""


def upsert_events(db: sqlite3.Connection, events: list[Event]) -> None:
    """Store the events that are new; call `changed()` after the commit."""
    received_at = utc_timestamp(datetime.now(UTC))
    db.executemany(_INSERT_NEW, [_row(e, received_at) for e in events])


# Waiters on new events. Writers run on scheduler and threadpool threads, waiters
# on one or more event loops, so each waiter is woken with call_soon_threadsafe.
_waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
_waiters_lock = threading.Lock()


def changed() -> None:
    """Wake every waiter. Call after a commit that added events."""
    with _waiters_lock:
        waiters = list(_waiters)
    for loop, event in waiters:
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:  # the waiter's loop is closed
            pass


@asynccontextmanager
async def watch() -> AsyncIterator[asyncio.Event]:
    """An event that `changed()` sets. Clear it before each check, so a commit
    during the check wakes the next wait."""
    waiter = (asyncio.get_running_loop(), asyncio.Event())
    with _waiters_lock:
        _waiters.add(waiter)
    try:
        yield waiter[1]
    finally:
        with _waiters_lock:
            _waiters.discard(waiter)


def ingest_event(event: Event) -> tuple[int, bool]:
    """Store one event unless its (source, external_id) exists: (its id, created).

    Check before INSERT inside the write transaction so duplicate ingests do not
    advance SQLite's AUTOINCREMENT sequence and create false watcher cursor gaps.
    """
    with closing(connect("activity")) as db, transaction(db, write=True):
        existing = db.execute(
            "SELECT id FROM events WHERE source = ? AND external_id = ?",
            (event.source, redact_secrets(event.external_id)),
        ).fetchone()
        if existing is not None:
            return existing[0], False
        row = db.execute(
            _INSERT + " RETURNING id", _row(event, utc_timestamp(datetime.now(UTC)))
        ).fetchone()
    changed()
    return row[0], True


RECEIPT_RETENTION = timedelta(days=7)


def record_delivery(delivery_id: str, events: list[Event]) -> bool:
    """Store a verified webhook's receipt and its events in one transaction; false
    (nothing written) when the delivery id was already received. An error leaves
    neither, so the provider's redelivery of the same id does the work."""
    with closing(connect("activity")) as db, transaction(db, write=True):
        received_at = utc_timestamp(datetime.now(UTC))
        new = db.execute(
            "INSERT INTO webhook_receipts (delivery_id, received_at) VALUES (?, ?)"
            " ON CONFLICT (delivery_id) DO NOTHING",
            (delivery_id, received_at),
        ).rowcount
        if not new:
            return False
        before = db.total_changes
        upsert_events(db, events)
        inserted = db.total_changes > before
    if inserted:
        changed()
    return True


def last_receipt(prefix: str) -> str | None:
    """When the newest kept receipt whose delivery id starts with `prefix` arrived."""
    with closing(connect("activity")) as db:
        return db.execute(
            "SELECT max(received_at) FROM webhook_receipts WHERE delivery_id >= ?"
            " AND delivery_id < ?",
            (prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1)),
        ).fetchone()[0]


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
        db.execute(
            "DELETE FROM webhook_receipts WHERE received_at < ?",
            (utc_timestamp(datetime.now(UTC) - RECEIPT_RETENTION),),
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


# A match on `extra[key]` compares its text form: a string as is, other scalars as
# their JSON text (541, true, false, null). A missing key or a nested value never
# matches.
_EXTRA_MATCH = """
    CASE json_type(extra, ?)
        WHEN 'text' THEN extra ->> ?
        WHEN 'object' THEN NULL
        WHEN 'array' THEN NULL
        ELSE extra -> ?
    END = ?
"""


def _filters(
    db: sqlite3.Connection,
    *,
    source: str | None,
    kinds: set[str],
    q: str | None,
    scope: str | None = None,
    actor: str | None = None,
    match: tuple[tuple[str, str], ...] = (),
) -> tuple[list[str], list]:
    filters, params = [], []
    for column, value in (("source", source), ("scope", scope), ("actor", actor)):
        if value:
            filters.append(f"{column} = ?")
            params.append(value)
    if kinds:
        placeholders = ",".join("?" for _ in kinds)
        filters.append(f"kind IN ({placeholders})")
        params.extend(kinds)
    if q:
        db.create_function("casefold", 1, str.casefold, deterministic=True)
        filters.append("instr(casefold(title), ?) > 0")
        params.append(q.casefold())
    for key, value in match:
        path = f'$."{key}"'
        filters.append(_EXTRA_MATCH)
        params.extend((path, path, path, value))
    return filters, params


STREAM_COLUMNS = f"{EVENT_COLUMNS}, external_id, extra, received_at"


def _stream_events(rows) -> list[dict]:
    return [dict(row, extra=json.loads(row["extra"])) for row in rows]


def list_events(
    *,
    source: str | None,
    kinds: set[str],
    q: str | None,
    before: int | None,
    limit: int,
    after: int | None = None,
    scope: str | None = None,
    actor: str | None = None,
    match: tuple[tuple[str, str], ...] = (),
) -> dict:
    """Newest first from `before`, or, with `after`, the stream in ascending id
    order (ids above `after`) with each event's `external_id`, `extra`, and
    `received_at`."""
    with closing(connect("activity")) as db, transaction(db):
        filters, params = _filters(
            db,
            source=source,
            kinds=kinds,
            q=q,
            scope=scope,
            actor=actor,
            match=match,
        )
        if before is not None:
            filters.append(
                "(occurred_at, id) < (SELECT occurred_at, id FROM events WHERE id = ?)"
            )
            params.append(before)
        if after is not None:
            filters.append("id > ?")
            params.append(after)
            columns, order = STREAM_COLUMNS, "id"
        else:
            columns, order = EVENT_COLUMNS, "occurred_at DESC, id DESC"
        where = "WHERE " + " AND ".join(filters) if filters else ""
        rows = db.execute(
            f"SELECT {columns} FROM events {where} ORDER BY {order} LIMIT ?",
            (*params, limit + 1),
        ).fetchall()
    page = rows[:limit]
    events = _stream_events(page) if after is not None else [dict(r) for r in page]
    return {
        "events": events,
        "next": str(rows[limit - 1]["id"]) if len(rows) > limit else None,
    }


# Rows one wait check reads at most past its cursor. A check that runs out returns
# at once with the last id it scanned, so the client continues from there.
SCAN_BUDGET = 5000


def wait_check(
    *,
    after: int | None,
    source: str | None,
    kinds: set[str],
    q: str | None,
    scope: str | None,
    actor: str | None,
    match: tuple[tuple[str, str], ...],
    limit: int,
) -> tuple[dict, bool]:
    """One read of the stream above `after` (None: the head): (response, done).

    In one read transaction, so every id up to the head it sees is committed:
    SQLite serializes writers and AUTOINCREMENT assigns ids inside the write. The
    head is the sequence, not max(id), so deleting the newest row never lowers it.
    `done` is false only when nothing matched and the scan reached the head.
    """
    with closing(connect("activity")) as db, transaction(db):
        head = db.execute(
            "SELECT coalesce((SELECT seq FROM sqlite_sequence WHERE name = 'events'), 0)"
        ).fetchone()[0]
        if after is None:
            after = head
        if after > head:
            return {
                "events": [],
                "cursor": str(head),
                "timed_out": False,
                "reset_required": True,
            }, True
        bound = db.execute(
            "SELECT id FROM events WHERE id > ? ORDER BY id LIMIT 1 OFFSET ?",
            (after, SCAN_BUDGET - 1),
        ).fetchone()
        upper = bound[0] if bound is not None else head
        filters, params = _filters(
            db,
            source=source,
            kinds=kinds,
            q=q,
            scope=scope,
            actor=actor,
            match=match,
        )
        where = " AND ".join(["id > ?", "id <= ?", *filters])
        rows = db.execute(
            f"SELECT {STREAM_COLUMNS} FROM events WHERE {where} ORDER BY id LIMIT ?",
            (after, upper, *params, limit),
        ).fetchall()
    events = _stream_events(rows)
    cursor = events[-1]["id"] if events else upper
    response = {
        "events": events,
        "cursor": str(cursor),
        "timed_out": False,
        "reset_required": False,
    }
    return response, bool(events) or upper < head


def list_sources() -> dict:
    with closing(connect("activity")) as db, transaction(db):
        # Only the sources; per-feed cursor rows ("neenmachine:tasks") stay internal.
        rows = db.execute(
            "SELECT name, status, last_polled_at, last_success_at, error FROM source_state"
            f" WHERE name IN ({','.join('?' * len(KINDS))}) ORDER BY name",
            tuple(KINDS),
        ).fetchall()
        # ...but a failing feed is a neenmachine failure the operator must see.
        failed_feed = db.execute(
            "SELECT error FROM source_state WHERE name LIKE 'neenmachine:%'"
            " AND status = 'failed' ORDER BY name LIMIT 1"
        ).fetchone()
    sources = [dict(row) for row in rows]
    for source in sources:
        if (
            source["name"] == "neenmachine"
            and failed_feed
            and source["status"] != "failed"
        ):
            source.update(status="failed", error=failed_feed["error"])
    return {
        "sources": sources,
        "kinds": KINDS,
        "ingest_kinds": INGEST_KINDS,
        "extra_keys": EXTRA_KEYS,
    }
