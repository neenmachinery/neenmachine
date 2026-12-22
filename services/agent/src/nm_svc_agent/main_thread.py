"""Canonical inbox and outbox storage for trusted, authenticated adapters.

The migration is dormant until cutover calls MainThread.open in place of the old
writers. It archives legacy conversations in place, leaving their session IDs,
transcripts and channel tables intact. The previous writer can still open the DB
without a downgrade migration; it does not know about queued events or egress.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Literal
from uuid import NAMESPACE_URL, uuid4, uuid5

from nm_core.agent import EVENT_LIMIT, HOST_EVENT_LIMIT, TOKEN_LIMIT
from nm_core.db import BUSY_TIMEOUT, DatabaseBusy, connect, transaction

from . import improvements
from .context import MAX_BYTES, invalid, too_large
from .conversations import (
    _Database,
    attachment_fields,
    insert_conversation,
    key,
    message,
    now,
    step_fields,
)
from .imessage_contract import (
    MAX_CALL_MEDIA,
    MAX_MESSAGE_PARTS,
    MAX_TEXT_UNITS,
    join_reply_texts,
    utf16_units,
)
from .steps import (
    Call,
    Reasoning,
    detail,
    reasoning_detail,
    reasoning_id,
    reasoning_view,
    view,
)
from .tapback import EVENT_PREFIX, REACT

INTERRUPT_NOTICE = "interrupted; please send it again"
# The stop confirmation a stopped text turn sends, by who asked for the stop.
STOP_NOTICES = {"web": "stopped from web", "imessage": "stopped"}
# The host notice of a turn the model could not finish (no text, or a lost
# engine): texted for a text event, else on the web transcript.
FAILURE_NOTICE = "could not complete this request; please try again"
# Terminal reasons of a stop: a cancel before send or an explicit abort.
STOP_REASONS = ("cancelled_before_send", "user_stop")

# `host`: an event the host enqueues itself (enqueue_host_event); it has no
# reply route. Only `message` (main_thread_messages) texts the operator.
Channel = Literal["web", "imessage", "host"]
# The host event kind of the reminder after a text turn that sent no message.
NOTICE_KIND = "host_notice"
# The MCP tools, bare and as zeta names them under the "nm" server.
_WRITE_TOOLS = frozenset({"nm_write", "nm__nm_write"})
_MESSAGE_TOOLS = frozenset({"message", "nm__message"})
_HOST_KIND = re.compile(r"[a-z][a-z0-9_]{0,63}")
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True, kw_only=True)
class Presentation:
    format: Literal["markdown", "plain_text"]
    verbosity: Literal["normal", "short"]
    max_chunk_chars: int = 0  # zero means no chunking


@dataclass(frozen=True, slots=True, kw_only=True)
class ChannelEvent:
    channel: Channel
    external_thread: str
    external_message_id: str
    sent_at: datetime
    text: str
    presentation: Presentation
    # A web event's resolved page context ({"data", "label"}), stored as sent.
    context: dict | None = None


@dataclass(frozen=True, slots=True)
class Receipt:
    id: str
    conversation_id: str
    delivery_id: str | None
    state: Literal["accepted", "refused"]
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class Media:
    """One attachment of a `message`: an artifact sent as a file, never a path."""

    id: str
    artifact_id: str
    name: str
    mime: str
    size: int


@dataclass(frozen=True, slots=True)
class Reaction:
    """One reply.react of an event: a tapback on the event's own external message."""

    id: str
    type: str


@dataclass(frozen=True, slots=True)
class Outbound:
    """One item of the iMessage outbox: a `message` text or attachment, or a
    host notice or tapback of an event (`main_thread_outbound`)."""

    id: str
    event_id: str | None  # None for a `message` item: it has no event
    # None for a `message` item: the adapter sends it to its one verified
    # direct chat (the operator), never to an address the model gave.
    external_thread: str | None
    payload: str  # a media or reaction row's payload is its transcript text
    presentation: Presentation
    media: Media | None = None
    reaction: str | None = None  # a tapback type, sent to `reply_to`
    reply_to: str | None = None  # the Linq message id it replies to
    # Dormant NM-283 S3 release fields (populated only by release-aware outbox).
    release_id: str | None = None
    release_media: tuple[Media, ...] = ()


@dataclass(frozen=True, slots=True)
class Delivery:
    id: str
    delivery_id: str
    text: str
    state: str
    channel: str
    sent_at: str
    format: str
    verbosity: str
    max_chunk_chars: int
    context: str | None  # canonical JSON, byte-identical on every retry
    alternative: str | None = None
    # (event id, sent_at) of the texts joined to this turn (claim_next), in order.
    joined: tuple[tuple[str, str], ...] = ()


# Every delivery has the same authority. The NOT NULL `authority` column of
# events is legacy: new rows write LEGACY_AUTHORITY, and nothing reads it.
LEGACY_AUTHORITY = "interactive"
_DELIVERY = """id,delivery_id,text,state,channel,sent_at,format,verbosity,max_chunk_chars,context"""
# A `message` text: plain text, chunked as the adapter's default.
MESSAGE_PRESENTATION = Presentation(format="plain_text", verbosity="short")
MAX_MESSAGE_CHARS = 4000


@dataclass(frozen=True, slots=True)
class UsageLimit:
    notice: str
    alternative: str | None = None


@dataclass(frozen=True, slots=True)
class ReplayTurn:
    id: str
    terminal: str
    delivery_id: str | None
    replies: tuple[tuple[str, str], ...]
    # Top-level tool calls and nonblank thinking parts, in history order.
    steps: tuple[Call | Reasoning, ...] = ()
    usage_limit: UsageLimit | None = None


@dataclass(frozen=True, slots=True)
class Steer:
    """Durable mapping from a same-chat follow-up event to its active head."""

    event_id: str
    head_id: str
    delivery_id: str
    state: Literal[
        "reserved", "queued", "delivered", "dropped", "cancelled", "projected"
    ]
    outcome: Literal["delivered", "dropped"] | None
    reason: str | None
    created_at: str
    settled_at: str | None
    projected_at: str | None


@dataclass(frozen=True, slots=True)
class StopRequest:
    """Durable logical-head stop ownership returned with all mapped steers."""

    head_id: str
    requested_by: Literal["web", "imessage"]
    steers: tuple[Steer, ...]


@dataclass(frozen=True, slots=True)
class ChatStop:
    """Atomic chat-scoped stop result: cancelled queued events and stopped heads."""

    cancelled_queued: tuple[str, ...]
    stopped_heads: tuple[StopRequest, ...]


@dataclass(frozen=True, slots=True)
class ReplyRelease:
    """One deterministic coalesced reply bundle for an iMessage logical head."""

    id: str
    head_id: str
    reply_to: str | None
    released_at: str
    outcome: Literal["sent", "dropped"] | None
    acknowledged_at: str | None


@dataclass(frozen=True, slots=True)
class HeldSource:
    """One immutable held `message()` call and its media in source order."""

    id: str
    text: str
    reply_to: str | None
    media: tuple[Media, ...]


@dataclass(frozen=True, slots=True)
class ReplyBundle:
    """Immutable coalesced reply bundle constructed from held `message()` calls."""

    release_id: str
    head_id: str
    text: str
    reply_to: str | None
    media: tuple[Media, ...]
    source_message_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StopPlan:
    """Read-only durable stop ownership view for a logical head."""

    head_id: str
    head_delivery_id: str
    head_state: str
    requested_by: Literal["web", "imessage"] | None
    steers: tuple[Steer, ...]
    joined_ids: tuple[str, ...]
    held_message_ids: tuple[str, ...]
    awaiting_fallback_ids: tuple[str, ...]


class ThreadInvariant(ValueError):
    pass


class ReplyRefused(Exception):
    """reply.react, `message` reply_to, or held aggregate limit was refused."""

    def __init__(
        self,
        code: Literal[
            "no_active_event",
            "not_texted",
            "no_message",
            "unknown_event",
            "empty_text",
            "too_many_attachments",
            "reply_too_many_parts",
            "reply_text_too_long",
        ],
    ):
        super().__init__(code)
        self.code = code


class StopRefused(Exception):
    """The event is in the requester's scope but not in the expected state."""

    def __init__(self, code: Literal["not_queued", "not_running"]):
        super().__init__(code)
        self.code = code


_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS main_thread (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        conversation_id TEXT NOT NULL UNIQUE REFERENCES conversations(id)
    )""",
    """CREATE TABLE IF NOT EXISTS main_thread_events (
        seq INTEGER PRIMARY KEY,
        id TEXT NOT NULL UNIQUE,
        conversation_id TEXT NOT NULL REFERENCES main_thread(conversation_id),
        channel TEXT NOT NULL CHECK (channel IN ('web','imessage','host')),
        external_thread TEXT NOT NULL,
        external_message_id TEXT NOT NULL,
        sent_at TEXT NOT NULL,
        text TEXT NOT NULL,
        authority TEXT NOT NULL CHECK (authority IN ('interactive','read_only')),
        format TEXT NOT NULL CHECK (format IN ('markdown','plain_text')),
        verbosity TEXT NOT NULL CHECK (verbosity IN ('normal','short')),
        max_chunk_chars INTEGER NOT NULL CHECK (max_chunk_chars >= 0),
        state TEXT NOT NULL DEFAULT 'queued',
        delivery_id TEXT NOT NULL UNIQUE,
        context TEXT,
        UNIQUE (channel, external_thread, external_message_id),
        UNIQUE (id, channel)
    )""",
    """CREATE TABLE IF NOT EXISTS main_thread_usage_retries (
        event_id TEXT PRIMARY KEY REFERENCES main_thread_events(id),
        delivery_id TEXT NOT NULL UNIQUE, alternative TEXT NOT NULL, notice TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS main_thread_queue
        ON main_thread_events(state,sent_at,seq)""",
    """CREATE TABLE IF NOT EXISTS main_thread_receipts (
        id TEXT PRIMARY KEY, channel TEXT NOT NULL, external_thread TEXT NOT NULL,
        external_message_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
        received_at TEXT NOT NULL, event_id TEXT REFERENCES main_thread_events(id), reason TEXT,
        CHECK ((event_id IS NULL) <> (reason IS NULL)),
        UNIQUE(channel, external_thread, external_message_id)
    )""",
    """CREATE TABLE IF NOT EXISTS main_thread_daily_admission (
        day TEXT PRIMARY KEY, accepted_events INTEGER NOT NULL CHECK (accepted_events BETWEEN 1 AND 200)
    )""",
    # Host events admitted per UTC day: their share of the daily admission, so
    # they never use the operator's web and iMessage share. Each also counts in
    # main_thread_daily_admission.
    """CREATE TABLE IF NOT EXISTS main_thread_daily_host_admission (
        day TEXT PRIMARY KEY, accepted_events INTEGER NOT NULL CHECK (accepted_events >= 1)
    )""",
    """CREATE TABLE IF NOT EXISTS main_thread_warnings (
        id TEXT PRIMARY KEY, metric TEXT NOT NULL, day TEXT NOT NULL, percent INTEGER NOT NULL
    )""",
    # The host's own texts about an iMessage event: stop, interrupt, and
    # account-limit notices, and the event's tapbacks.
    """CREATE TABLE IF NOT EXISTS main_thread_outbound (
        seq INTEGER PRIMARY KEY,
        id TEXT NOT NULL UNIQUE,
        event_id TEXT NOT NULL,
        channel TEXT NOT NULL,
        payload TEXT NOT NULL,
        acknowledged_at TEXT,
        FOREIGN KEY (event_id, channel) REFERENCES main_thread_events(id, channel)
    )""",
    # One row per `message` call: the agent's text to the operator, committed
    # in the call. `event_id` is the event active at the call (none in a wake
    # turn): it places the row in that turn and is never an address.
    # `reply_to` is the Linq message id of the text it answers.
    """CREATE TABLE IF NOT EXISTS main_thread_messages (
        seq INTEGER PRIMARY KEY,
        id TEXT NOT NULL UNIQUE,
        text TEXT NOT NULL,
        reply_to TEXT,
        event_id TEXT REFERENCES main_thread_events(id),
        created_at TEXT NOT NULL,
        acknowledged_at TEXT
    )""",
    # A message's attachments, sent after its text, in order.
    """CREATE TABLE IF NOT EXISTS main_thread_message_media (
        seq INTEGER PRIMARY KEY,
        id TEXT NOT NULL UNIQUE,
        message_id TEXT NOT NULL REFERENCES main_thread_messages(id),
        artifact_id TEXT NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL,
        size INTEGER NOT NULL,
        acknowledged_at TEXT
    )""",
    # reply.react rows, bound to the event that was active.
    """CREATE TABLE IF NOT EXISTS main_thread_reactions (
        seq INTEGER PRIMARY KEY,
        id TEXT NOT NULL UNIQUE,
        event_id TEXT NOT NULL REFERENCES main_thread_events(id),
        reaction TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS main_thread_outbox
        ON main_thread_outbound(channel,seq) WHERE acknowledged_at IS NULL""",
    """CREATE UNIQUE INDEX IF NOT EXISTS main_thread_active ON main_thread_events((1))
        WHERE state IN ('dispatching','running')""",
    """CREATE TABLE IF NOT EXISTS main_thread_runner (
        singleton INTEGER PRIMARY KEY REFERENCES main_thread(singleton),
        operation_id TEXT NOT NULL UNIQUE,
        phase TEXT NOT NULL DEFAULT 'absent',
        cursor TEXT,
        block TEXT, blocked_at TEXT, blocked_event TEXT REFERENCES main_thread_events(id),
        status_id TEXT, budget_window TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS main_thread_terminals (
        event_id TEXT PRIMARY KEY REFERENCES main_thread_events(id), reason TEXT NOT NULL,
        requested_by TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS main_thread_aborts (
        event_id TEXT PRIMARY KEY REFERENCES main_thread_events(id), requested_by TEXT
    )""",
    # A text joined to its head's turn at claim (state 'joined'): it ends
    # with the head, with the same terminal.
    """CREATE TABLE IF NOT EXISTS main_thread_joins (
        event_id TEXT PRIMARY KEY REFERENCES main_thread_events(id),
        head_id TEXT NOT NULL REFERENCES main_thread_events(id)
    )""",
    # Authoritative steer mapping for active-head follow-up texts (dormant in
    # NM-283 S2; activated in S4). Retained permanently for status/replay.
    """CREATE TABLE IF NOT EXISTS main_thread_steers (
        event_id TEXT PRIMARY KEY REFERENCES main_thread_events(id),
        head_id TEXT NOT NULL REFERENCES main_thread_events(id),
        delivery_id TEXT NOT NULL UNIQUE,
        state TEXT NOT NULL CHECK (state IN
            ('reserved','queued','delivered','dropped','cancelled','projected')),
        outcome TEXT CHECK (outcome IN ('delivered','dropped')),
        reason TEXT,
        created_at TEXT NOT NULL,
        settled_at TEXT,
        projected_at TEXT
    )""",
    """CREATE INDEX IF NOT EXISTS main_thread_steers_head
        ON main_thread_steers(head_id, state)""",
    # Held `message()` rows belonging to an active iMessage logical head
    # (dormant in NM-283 S2; activated in S4).
    """CREATE TABLE IF NOT EXISTS main_thread_message_holds (
        message_id TEXT PRIMARY KEY REFERENCES main_thread_messages(id),
        head_id TEXT NOT NULL REFERENCES main_thread_events(id)
    )""",
    """CREATE INDEX IF NOT EXISTS main_thread_message_holds_head
        ON main_thread_message_holds(head_id)""",
    # One deterministic physical reply bundle per iMessage logical head
    # (dormant in NM-283 S2; activated in S4).
    """CREATE TABLE IF NOT EXISTS main_thread_reply_releases (
        id TEXT PRIMARY KEY,
        head_id TEXT NOT NULL UNIQUE REFERENCES main_thread_events(id),
        reply_to TEXT,
        released_at TEXT NOT NULL,
        outcome TEXT CHECK (outcome IN ('sent','dropped')),
        acknowledged_at TEXT
    )""",
    # Live context compactions of the resident root session (NM-260 R1c).
    # Metadata only; pruned to 90 days at startup and on insert.
    """CREATE TABLE IF NOT EXISTS memory_compactions (
        id INTEGER PRIMARY KEY,
        session_id TEXT NOT NULL,
        started_at TEXT,
        ended_at TEXT NOT NULL,
        token_count INTEGER NULL,
        turn INTEGER NULL
    )""",
    """CREATE INDEX IF NOT EXISTS memory_compactions_ended
        ON memory_compactions(ended_at, id)""",
)

COMPACTION_RETENTION = timedelta(days=90)
# Bounds stored compaction ints to non-negative values safe in SQLite and JS.
MAX_COMPACTION_INT = 2**53 - 1


def utc_now(at: datetime | None = None) -> str:
    return (at or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="microseconds")


def _compaction_cutoff(at: datetime | None = None) -> str:
    return utc_now((at or datetime.now(UTC)) - COMPACTION_RETENTION)


def _bounded_compaction_int(value) -> int | None:
    return value if type(value) is int and 0 <= value <= MAX_COMPACTION_INT else None


def _prune_compactions(db, at: datetime | None = None) -> int:
    return db.execute(
        "DELETE FROM memory_compactions WHERE ended_at < ?",
        (_compaction_cutoff(at),),
    ).rowcount


def list_compactions(limit: int = 50, *, at: datetime | None = None) -> dict:
    """Compactions from the last 90 days newest first, with the 90-day total."""
    cutoff = _compaction_cutoff(at)
    with closing(connect("agent")) as db, transaction(db):
        total = db.execute(
            "SELECT COUNT(*) FROM memory_compactions WHERE ended_at >= ?",
            (cutoff,),
        ).fetchone()[0]
        rows = db.execute(
            """SELECT id, session_id, started_at, ended_at, token_count, turn
            FROM memory_compactions
            WHERE ended_at >= ?
            ORDER BY ended_at DESC, id DESC
            LIMIT ?""",
            (cutoff, limit),
        ).fetchall()
    return {"items": [dict(row) for row in rows], "total_90d": total}


# Routing state of the removed reply routing (causes, wakes, reply.thread,
# reply.attach): internal rows, never user data. An older release recreates
# them empty at its own _open.
_DROPPED = (
    "main_thread_reply_wakes",
    "main_thread_wakes",
    "main_thread_causes",
    "main_thread_threaded",
    "main_thread_media",
)


def _open():
    # Reuse the conversation/transcript schema, without starting its SSE writer.
    _Database.initialize()
    with closing(connect("agent")) as db:
        conversation_id = _migrate(db)
        _allow_host_events(db)
        return conversation_id


def _allow_host_events(db):
    """Rebuild main_thread_events of an older release so its channel CHECK
    admits `host` (SQLite cannot change a CHECK in place). The documented
    table rebuild: foreign keys off, copy, drop, rename, check, on again."""
    sql = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='main_thread_events'"
    ).fetchone()[0]
    if "'host'" in sql:
        return
    events = next(s for s in _SCHEMA if "main_thread_events (" in s)
    columns = """seq,id,conversation_id,channel,external_thread,external_message_id,
        sent_at,text,authority,format,verbosity,max_chunk_chars,state,delivery_id,context"""
    db.execute("PRAGMA foreign_keys=OFF")
    try:
        with transaction(db, write=True):
            db.execute(
                events.replace(
                    "IF NOT EXISTS main_thread_events", "main_thread_events_host"
                )
            )
            db.execute(
                f"""INSERT INTO main_thread_events_host({columns})
                SELECT {columns} FROM main_thread_events"""
            )
            db.execute("DROP TABLE main_thread_events")
            db.execute(
                "ALTER TABLE main_thread_events_host RENAME TO main_thread_events"
            )
            for statement in _SCHEMA:
                if "ON main_thread_events(" in statement:
                    db.execute(statement)
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ThreadInvariant("event rebuild broke a reference")
    finally:
        db.execute("PRAGMA foreign_keys=ON")


def _migrate(db):
    with transaction(db, write=True):
        for table in _DROPPED:
            db.execute(f"DROP TABLE IF EXISTS {table}")
        for statement in _SCHEMA:
            db.execute(statement)
        if "status_id" not in {
            column["name"]
            for column in db.execute("PRAGMA table_info(main_thread_runner)")
        }:
            db.execute("ALTER TABLE main_thread_runner ADD COLUMN status_id TEXT")
            db.execute(
                "UPDATE main_thread_runner SET status_id=? WHERE block IS NOT NULL",
                (uuid4().hex,),
            )
        for table, columns in (
            ("main_thread_events", ("context",)),
            ("main_thread_runner", ("budget_window",)),
            ("main_thread_terminals", ("requested_by",)),
            ("main_thread_aborts", ("requested_by",)),
            ("main_thread_outbound", ("reaction_id", "created_at")),
        ):
            existing = {
                row["name"] for row in db.execute(f"PRAGMA table_info({table})")
            }
            for column in columns:
                if column not in existing:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
        db.execute("DROP TABLE IF EXISTS main_thread_tree_usage")
        db.execute("DROP TABLE IF EXISTS main_thread_token_days")
        row = db.execute("SELECT conversation_id FROM main_thread").fetchone()
        if row is None:
            conversation_id = uuid4().hex
            insert_conversation(db, conversation_id, "Main")
            db.execute("INSERT INTO main_thread VALUES (1,?)", (conversation_id,))
        else:
            conversation_id = row["conversation_id"]
        db.execute(
            "INSERT OR IGNORE INTO main_thread_runner(singleton,operation_id) VALUES (1,?)",
            (uuid4().hex,),
        )
        # Include any conversations created by an older binary after rollback.
        db.execute(
            "UPDATE conversations SET archived_at=? WHERE id<>? AND archived_at IS NULL",
            (now(), conversation_id),
        )
        _prune_compactions(db)
        return conversation_id


def _receipt(db, route):
    row = db.execute(
        """SELECT r.id,r.conversation_id,e.delivery_id,
                  CASE WHEN e.id IS NULL THEN 'refused' ELSE 'accepted' END,r.reason
           FROM main_thread_receipts r LEFT JOIN main_thread_events e ON r.event_id=e.id
           WHERE r.channel=? AND r.external_thread=? AND r.external_message_id=?""",
        route,
    ).fetchone()
    if row:
        return Receipt(*row)
    # Dormant slice-2 events predate host admission timestamps. Do not
    # invent a day or charge their retry to today's counter.
    row = db.execute(
        """SELECT id,conversation_id,delivery_id FROM main_thread_events
           WHERE channel=? AND external_thread=? AND external_message_id=?""",
        route,
    ).fetchone()
    if row:
        return Receipt(*row, "accepted")


def _warn(db, metric, day, used, limit):
    for percent in (70, 90):
        if used * 100 >= limit * percent:
            db.execute(
                "INSERT OR IGNORE INTO main_thread_warnings VALUES (?,?,?,?)",
                (key("main", metric, day, percent), metric, day, percent),
            )


def _bound_session(db):
    return db.execute("""SELECT zeta_session FROM conversations JOIN main_thread
        ON conversations.id=main_thread.conversation_id""").fetchone()[0]


def _observe_window(db, snapshot):
    if snapshot["root_session_id"] != _bound_session(db):
        raise ThreadInvariant("tree root mismatch")
    raw = db.execute("SELECT budget_window FROM main_thread_runner").fetchone()[0]
    previous = json.loads(raw) if raw else None
    if previous is None or (
        snapshot["window_id"] > previous["window_id"]
        or snapshot["window_id"] == previous["window_id"]
        and all(snapshot["used"][k] >= n for k, n in previous["used"].items())
    ):
        db.execute(
            "UPDATE main_thread_runner SET budget_window=?", (json.dumps(snapshot),)
        )
        previous = snapshot
    return "tree_budget_exhausted" if previous["state"] == "exhausted" else None


def _admission_refusal(db, day, snapshot):
    if snapshot is not None and (reason := _observe_window(db, snapshot)):
        return reason
    count = db.execute(
        """INSERT INTO main_thread_daily_admission VALUES (?,1)
           ON CONFLICT(day) DO UPDATE SET accepted_events=accepted_events+1
           WHERE accepted_events < ? RETURNING accepted_events""",
        (day, EVENT_LIMIT),
    ).fetchone()
    if not count:
        return "daily_event_limit"
    _warn(db, "events", day, count[0], EVENT_LIMIT)
    return None


def _host_admission_refusal(db, day):
    """Admit one host event: at most HOST_EVENT_LIMIT a UTC day, and each one
    also counts toward the daily event admission."""
    row = db.execute(
        "SELECT accepted_events FROM main_thread_daily_host_admission WHERE day=?",
        (day,),
    ).fetchone()
    if row is not None and row[0] >= HOST_EVENT_LIMIT:
        return "host_event_limit"
    if reason := _admission_refusal(db, day, None):
        return reason
    db.execute(
        """INSERT INTO main_thread_daily_host_admission VALUES (?,1)
           ON CONFLICT(day) DO UPDATE SET accepted_events=accepted_events+1""",
        (day,),
    )
    return None


def _validate_inbound(event):
    if event.sent_at.utcoffset() is None:
        raise ValueError("Expected a timezone-aware send time.")
    # A host event comes only through enqueue_host_event, never an adapter.
    if event.channel not in ("web", "imessage"):
        raise ValueError("Invalid event channel.")
    page = event.context
    if page is not None and (
        event.channel != "web"
        or not isinstance(page, dict)
        or set(page) != {"data", "label"}
        or not isinstance(page["label"], str)
    ):
        raise invalid()


def _canonical(value):
    # zeta's host_context size: compact sorted JSON without ASCII escaping.
    try:
        return json.dumps(
            value,
            allow_nan=False,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    except TypeError, ValueError, UnicodeError, RecursionError:
        raise invalid() from None


def host_context(delivery: Delivery) -> dict:
    """The data-only channel envelope sent with a delivery (D4).

    Built only from stored columns, so a retried send is byte-identical. Holds
    no external address. Raises ContextError 413 when it exceeds zeta's limit.
    A host event has no `reply`: its `host_event` says why the turn runs.
    """
    data = {
        "kind": "channel_event",
        "schema": 1,
        "channel": delivery.channel,
        "event_id": delivery.id,
        "sent_at": delivery.sent_at,
    }
    if delivery.channel == "host":
        data["host_event"] = json.loads(delivery.context)
    else:
        data["reply"] = {
            "channel": delivery.channel,
            "format": delivery.format,
            "verbosity": delivery.verbosity,
            "max_chunk_chars": delivery.max_chunk_chars,
        }
        if delivery.context is not None:
            data["page_context"] = json.loads(delivery.context)
    if delivery.joined:
        data["joined"] = [
            {"event_id": event, "sent_at": sent} for event, sent in delivery.joined
        ]
    value = {"label": "channel event", "data": data}
    if len(_canonical(value)) > MAX_BYTES:
        raise too_large()
    return value


def _enqueue(db, event, route, bound, snapshot):
    if receipt := _receipt(db, route):
        return receipt
    _validate_inbound(event)
    if _bound_session(db) != bound:
        raise ThreadInvariant("admission session changed")
    received = now()
    reason = _admission_refusal(db, received[:10], snapshot)
    return _write_receipt(db, event, route, received, reason)


def _enqueue_host(db, kind, payload, dedupe_key, *, host_share=True):
    """One host event, admitted within the host share of the daily event
    count (`_host_admission_refusal`), or only within the daily event count
    when `host_share` is False, and deduped by `dedupe_key`: a repeat returns
    the first acceptance and writes nothing. A refusal writes nothing, so a
    later call can retry."""
    route = ("host", "host", dedupe_key)
    if receipt := _receipt(db, route):
        return receipt
    if type(kind) is not str or not _HOST_KIND.fullmatch(kind):
        raise ValueError("Invalid host event kind.")
    if (
        type(dedupe_key) is not str
        or not 1 <= len(dedupe_key.encode()) <= 256
        or not dedupe_key.isprintable()
    ):
        raise ValueError("Invalid host event dedupe key.")
    context = {"kind": kind, "payload": dict(payload)}
    encoded = _canonical(context).decode()
    received = now()
    day = received[:10]
    if host_share:
        reason = _host_admission_refusal(db, day)
    else:
        reason = _admission_refusal(db, day, None)
    if reason:
        conversation = db.execute("SELECT conversation_id FROM main_thread").fetchone()
        return Receipt(uuid4().hex, conversation[0], None, "refused", reason)
    event = ChannelEvent(
        channel="host",
        external_thread="host",
        external_message_id=dedupe_key,
        sent_at=datetime.fromisoformat(received),
        text=f"host event {kind}: {encoded}",
        presentation=Presentation(format="markdown", verbosity="normal"),
        context=context,
    )
    return _write_receipt(db, event, route, received, None)


def _write_receipt(db, event, route, received, reason):
    accepted = reason is None
    conversation = db.execute("SELECT conversation_id FROM main_thread").fetchone()[0]
    identity = uuid4().hex
    delivery = str(uuid4()) if accepted else None
    if accepted:
        policy = event.presentation
        stored = Delivery(
            identity,
            delivery,
            event.text,
            "queued",
            event.channel,
            event.sent_at.astimezone(UTC).isoformat(timespec="microseconds"),
            policy.format,
            policy.verbosity,
            policy.max_chunk_chars,
            None if event.context is None else _canonical(event.context).decode(),
        )
        host_context(stored)  # refuse an oversized envelope before any send
        db.execute(
            """INSERT INTO main_thread_events
               (id,conversation_id,channel,external_thread,external_message_id,
                sent_at,text,authority,format,verbosity,max_chunk_chars,delivery_id,
                context)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                identity,
                conversation,
                *route,
                stored.sent_at,
                event.text,
                LEGACY_AUTHORITY,
                policy.format,
                policy.verbosity,
                policy.max_chunk_chars,
                delivery,
                stored.context,
            ),
        )
    db.execute(
        "INSERT INTO main_thread_receipts VALUES (?,?,?,?,?,?,?,?)",
        (
            identity,
            *route,
            conversation,
            received,
            identity if accepted else None,
            reason,
        ),
    )
    return Receipt(
        identity, conversation, delivery, "accepted" if accepted else "refused", reason
    )


def _record_outbound(db, event_id, outbound_id, payload, reaction_id=None):
    if row := db.execute(
        """SELECT event_id,payload,reaction_id FROM main_thread_outbound
        WHERE id=?""",
        (outbound_id,),
    ).fetchone():
        if tuple(row) != (event_id, payload, reaction_id):
            raise ValueError("Outbound ID already belongs to a different reply.")
        return
    inserted = db.execute(
        """INSERT INTO main_thread_outbound(id,event_id,channel,payload,
           reaction_id,created_at) SELECT ?,id,channel,?,?,? FROM main_thread_events
           WHERE id=?""",
        (outbound_id, payload, reaction_id, now(), event_id),
    )
    if not inserted.rowcount:
        raise ValueError("Unknown source event.")


def _reply_target(db, event_id) -> str:
    """The Linq message id a tapback on `event_id` lands on, read in the
    caller's write transaction so the "still active" check and its insert are
    one step.

    Raises ReplyRefused unless the event is active, came by iMessage, and a text
    (not a sender's tapback, whose id names no Linq message) started it.
    """
    row = db.execute(
        """SELECT channel,external_message_id FROM main_thread_events
        WHERE id=? AND state IN ('dispatching','running')""",
        (event_id,),
    ).fetchone()
    if row is None:
        raise ReplyRefused("no_active_event")
    return _texted_message(row)


def _texted_message(row):
    if row[0] != "imessage":
        raise ReplyRefused("not_texted")
    if not row[1] or row[1].startswith(EVENT_PREFIX):
        raise ReplyRefused("no_message")
    return row[1]


def _reply_to(db, event_id) -> str:
    """The Linq message id of a past or current text event, for `message`
    `reply_to`. Raises ReplyRefused for an unknown, web, host, or tapback event."""
    row = db.execute(
        "SELECT channel,external_message_id FROM main_thread_events WHERE id=?",
        (event_id,),
    ).fetchone()
    if row is None:
        raise ReplyRefused("unknown_event")
    return _texted_message(row)


# The iMessage outbox: the host's event rows (notices, tapbacks), each
# `message` text, and each message attachment after its text, in the order
# they were committed. A row's id is unique across the three tables.
_OUTBOX = """SELECT * FROM (
    SELECT o.id,o.event_id,e.external_thread,o.payload,e.format,e.verbosity,
        e.max_chunk_chars,NULL AS media,NULL AS artifact_id,NULL AS name,
        NULL AS mime,NULL AS size,r.reaction,
        CASE WHEN r.id IS NOT NULL THEN e.external_message_id END AS reply_to,
        coalesce(o.created_at,'') AS at,0 AS rank,o.seq,o.acknowledged_at AS acked
    FROM main_thread_outbound o JOIN main_thread_events e ON e.id=o.event_id
    LEFT JOIN main_thread_reactions r ON r.id=o.reaction_id
    WHERE o.channel='imessage'
    UNION ALL
    SELECT id,NULL,NULL,text,:format,:verbosity,0,NULL,NULL,NULL,NULL,NULL,NULL,
        reply_to,created_at,0,seq,acknowledged_at
    FROM main_thread_messages
    UNION ALL
    SELECT a.id,NULL,NULL,'attached '||a.name,:format,:verbosity,0,a.id,
        a.artifact_id,a.name,a.mime,a.size,NULL,m.reply_to,m.created_at,1,a.seq,
        a.acknowledged_at
    FROM main_thread_message_media a JOIN main_thread_messages m ON m.id=a.message_id
) WHERE {where} ORDER BY at,rank,seq LIMIT 1"""


def _outbound(where, params):
    """One outbox row with the presentation it is texted with, or None."""
    with closing(connect("agent")) as db, transaction(db):
        row = db.execute(
            _OUTBOX.format(where=where),
            params
            | {
                "format": MESSAGE_PRESENTATION.format,
                "verbosity": MESSAGE_PRESENTATION.verbosity,
            },
        ).fetchone()
        if row is None:
            return None
        return Outbound(
            *row[:4],
            Presentation(
                format=row["format"],
                verbosity=row["verbosity"],
                max_chunk_chars=row["max_chunk_chars"],
            ),
            Media(*row[7:12]) if row["media"] else None,
            row["reaction"],
            row["reply_to"],
        )


def _next_outbound():
    return _outbound("acked IS NULL", {})


def _ack_outbound(outbound_id):
    with closing(connect("agent")) as db, transaction(db, write=True):
        at = now()
        return any(
            db.execute(
                f"""UPDATE {table} SET acknowledged_at=coalesce(acknowledged_at,?)
                WHERE id=?""",
                (at, outbound_id),
            ).rowcount
            for table in (
                "main_thread_outbound",
                "main_thread_messages",
                "main_thread_message_media",
            )
        )


class MainThread:
    def __init__(self, conversation_id: str):
        self.conversation_id = conversation_id

    @classmethod
    async def open(cls) -> MainThread:
        """Create or recover the singleton and archive legacy history atomically."""
        # The first WAL transition can report BUSY without waiting for SQLite's
        # configured timeout. Retry the idempotent startup, not normal writes.
        deadline = monotonic() + BUSY_TIMEOUT
        while True:
            try:
                return cls(await asyncio.to_thread(_open))
            except DatabaseBusy:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise
                await asyncio.sleep(min(0.02, remaining))

    async def enqueue(self, event: ChannelEvent, *, observe=None) -> Receipt:
        """First acceptance wins; replay of the same adapter key returns its receipt.

        Adapters supply bounded text and opaque IDs. Replies use the accepted
        channel and external thread, never an address supplied by the model.
        """
        route = (event.channel, event.external_thread, event.external_message_id)
        if receipt := await self._db(lambda db: _receipt(db, route)):
            return receipt
        bound = (await self.checkpoint())["session_id"]
        if bound and observe is None:
            raise ThreadInvariant("bound admission requires current tree status")
        snapshot = await observe(bound) if bound else None
        return await self._db(
            lambda db: _enqueue(db, event, route, bound, snapshot), write=True
        )

    async def observe_window(self, snapshot):
        return await self._db(lambda db: _observe_window(db, snapshot), write=True)

    async def budget_events(self, events):
        def write(db):
            for snapshot, warning in events:
                _observe_window(db, snapshot)
                if warning:
                    db.execute(
                        "INSERT OR IGNORE INTO main_thread_warnings VALUES (?,?,?,?)",
                        warning,
                    )

        if events:
            await self._db(write, write=True)

    async def warnings(self):
        """Warnings of the current budget window and of today's event admission."""

        def read(db):
            today = now()[:10]
            raw = db.execute("SELECT budget_window FROM main_thread_runner").fetchone()
            window = json.loads(raw[0])["window_id"] if raw and raw[0] else today
            return [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM main_thread_warnings WHERE day IN (?,?) ORDER BY rowid",
                    (window, today),
                )
            ]

        return await self._db(read)

    async def next_outbound(self, channel: Channel) -> Outbound | None:
        """Read the channel's oldest unacked item without advancing the outbox.

        Only iMessage has an outbox. Its single consumer uses the ID for send
        idempotency across retries.
        """
        if channel != "imessage":
            return None
        return await asyncio.to_thread(_next_outbound)

    async def outbound(self, channel: Channel, outbound_id: str) -> Outbound | None:
        """Read one of the channel's items, acknowledged or not (a resend)."""
        if channel != "imessage":
            return None
        return await asyncio.to_thread(_outbound, "id=:id", {"id": outbound_id})

    async def ack_outbound(self, channel: Channel, outbound_id: str) -> bool:
        """Acknowledge after external acceptance; repeated owner acks succeed."""
        if channel != "imessage":
            return False
        return await asyncio.to_thread(_ack_outbound, outbound_id)

    async def latest_text_chat(self) -> str | None:
        """The chat of the newest iMessage event, or None."""

        def read(db):
            row = db.execute(
                """SELECT external_thread FROM main_thread_events
                WHERE channel='imessage' ORDER BY seq DESC LIMIT 1"""
            ).fetchone()
            return row[0] if row else None

        return await self._db(read)

    async def enqueue_host_event(
        self, kind: str, payload: Mapping, dedupe_key: str
    ) -> Receipt:
        """Queue one host event (channel `host`) behind the waiting events.

        Committed before return. `dedupe_key` dedupes: a repeat returns the
        first accepted Receipt and writes nothing. It counts toward the daily
        event admission, and these host events have their own share of it
        (HOST_EVENT_LIMIT of EVENT_LIMIT a UTC day), so they never refuse the
        operator's web and iMessage events. Over either, a Receipt with state
        "refused" and reason "host_event_limit" or "daily_event_limit" is
        returned (nothing written), never raised. A
        host event has no reply route: its turn's text stays on the web
        transcript; the agent texts only through `message`. Its host context
        carries `host_event` ({kind, payload}). An invalid kind, key, or
        payload (not JSON, or over the envelope limit) raises ValueError or
        ContextError.
        """
        return await self._db(
            lambda db: _enqueue_host(db, kind, payload, dedupe_key), write=True
        )

    async def add_message(self, text, reply_to, attachments, *, event_id=None) -> str:
        """Commit one `message`: its text and attachments as outbox rows, in
        one transaction, bound to the event active now (if any) for its
        transcript place. `reply_to` is an event id (`_reply_to`). Returns its
        id; raises ReplyRefused and writes nothing for a bad `reply_to`."""
        id = uuid4().hex

        def write(db):
            target = None if reply_to is None else _reply_to(db, reply_to)
            active = _active(db)
            if event_id is not None and (active is None or active.id != event_id):
                raise ReplyRefused("no_active_event")
            improvements.check_review_message(db, active, text, bool(attachments))
            db.execute(
                """INSERT INTO main_thread_messages(id,text,reply_to,event_id,created_at)
                VALUES (?,?,?,?,?)""",
                (id, text, target, active.id if active else None, now()),
            )
            for fields in attachments:
                db.execute(
                    """INSERT INTO main_thread_message_media
                    (id,message_id,artifact_id,name,mime,size) VALUES (?,?,?,?,?,?)""",
                    (
                        uuid4().hex,
                        id,
                        fields["artifact_id"],
                        fields["name"],
                        fields["mime"],
                        fields["size"],
                    ),
                )
            if active is not None:
                improvements.finalize_event_batch(db, active.id, message_id=id)
            return id

        return await self._db(write, write=True)

    async def check_message_attachments(self, text, *, event_id):
        def read(db):
            active = _active(db)
            if event_id is not None and (active is None or active.id != event_id):
                raise ReplyRefused("no_active_event")
            improvements.check_review_message(db, active, text, True)

        await self._db(read)

    async def check_reply_to(self, event_id) -> None:
        """Raise ReplyRefused when `event_id` is no text a message can answer."""
        await self._db(lambda db: _reply_to(db, event_id))

    async def record_compaction(
        self,
        session_id: str,
        *,
        started_at: str | None = None,
        ended_at: str | None = None,
        token_count=None,
        turn=None,
        at: datetime | None = None,
    ) -> int:
        """Record one compaction_end of the resident root and prune >90d rows."""
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("Invalid compaction session_id.")
        ended = at or datetime.now(UTC)
        ended_str = (
            ended_at if isinstance(ended_at, str) and ended_at else utc_now(ended)
        )
        started_str = started_at if isinstance(started_at, str) and started_at else None
        tokens = _bounded_compaction_int(token_count)
        turn_no = _bounded_compaction_int(turn)

        def write(db):
            _prune_compactions(db, ended)
            cursor = db.execute(
                """INSERT INTO memory_compactions
                   (session_id, started_at, ended_at, token_count, turn)
                   VALUES (?,?,?,?,?)""",
                (session_id, started_str, ended_str, tokens, turn_no),
            )
            return cursor.lastrowid

        return await self._db(write, write=True)

    async def _db(self, operation, *, write=False):
        def run():
            with closing(connect("agent")) as db, transaction(db, write=write):
                return operation(db)

        # A cancelled caller can restart immediately. Do not release its controller
        # while a started sqlite transaction is still running in the worker.
        task = asyncio.create_task(asyncio.to_thread(run))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def daily_usage(self):
        at = datetime.now(UTC)
        day = at.date().isoformat()

        def read(db):
            row = db.execute(
                "SELECT accepted_events FROM main_thread_daily_admission WHERE day=?",
                (day,),
            ).fetchone()
            window = db.execute(
                "SELECT budget_window FROM main_thread_runner"
            ).fetchone()[0]
            budget = json.loads(window) if window else {}
            return row[0] if row else 0, budget

        events, budget = await self._db(read)
        tokens = (
            budget.get("used", {}).get("tokens")
            if budget.get("window_id") == day
            else None
        )
        return {
            "requests": events,
            "request_limit": EVENT_LIMIT,
            "tokens": tokens,
            "token_limit": TOKEN_LIMIT,
            "reset_at": (
                at.replace(hour=0, minute=0, second=0, microsecond=0)
                + timedelta(days=1)
            ).isoformat(),
            "blocked": events >= EVENT_LIMIT
            or (tokens is not None and tokens >= TOKEN_LIMIT),
        }

    async def checkpoint(self):
        def read(db):
            return dict(
                db.execute("""SELECT r.*,c.zeta_session AS session_id
                FROM main_thread_runner r JOIN main_thread m USING(singleton)
                JOIN conversations c ON c.id=m.conversation_id""").fetchone()
            )

        return await self._db(read)

    async def bind_session(self, operation_id, session_id):
        def write(db):
            if not db.execute(
                """UPDATE conversations SET zeta_session=?
                WHERE id=(SELECT conversation_id FROM main_thread JOIN main_thread_runner
                          USING(singleton) WHERE operation_id=?)
                AND (zeta_session IS NULL OR zeta_session=?)""",
                (session_id, operation_id, session_id),
            ).rowcount:
                raise ThreadInvariant("main root binding changed")

        await self._db(write, write=True)

    async def retire_operation(self, operation_id):
        """Use a new root operation id once a created root was refused unbound."""
        await self._db(
            lambda db: db.execute(
                """UPDATE main_thread_runner SET operation_id=? WHERE operation_id=?
                AND (SELECT zeta_session FROM conversations WHERE id=?) IS NULL""",
                (uuid4().hex, operation_id, self.conversation_id),
            ),
            write=True,
        )

    async def unbind_idle(self, session):
        """Release an idle root so the next attachment creates a fresh one.

        One transaction: the binding, the replay cursor, and the budget window
        move to the next root, which new_session creates under a new operation
        id (a crash before the bind retries the same idempotent creation).
        Refuses, changing nothing, while an event is active; queued events go
        to the new root.
        """

        def write(db):
            if _bound_session(db) != session or _active(db) is not None:
                return False
            db.execute(
                """UPDATE conversations SET zeta_session=NULL WHERE id=?
                AND zeta_session=?""",
                (self.conversation_id, session),
            )
            db.execute(
                """UPDATE main_thread_runner SET operation_id=?,cursor=NULL,
                phase='absent',budget_window=NULL""",
                (uuid4().hex,),
            )
            return True

        return await self._db(write, write=True)

    async def block(self, reason):
        def write(db):
            active = _active(db)
            db.execute(
                """UPDATE main_thread_runner SET block=?,blocked_at=?,blocked_event=?,status_id=?
                WHERE block IS NOT ? OR blocked_event IS NOT ?""",
                (
                    reason,
                    now(),
                    active.id if active else None,
                    uuid4().hex,
                    reason,
                    active.id if active else None,
                ),
            )

        await self._db(write, write=True)

    async def ready(self):
        await self._db(
            lambda db: db.execute(
                """UPDATE main_thread_runner SET phase='subscribed',
                status_id=CASE WHEN block IS NOT NULL OR status_id IS NULL THEN ? ELSE status_id END,
                block=NULL,blocked_at=NULL,blocked_event=NULL""",
                (uuid4().hex,),
            ),
            write=True,
        )

    async def publication_batch(self, after):
        """Read a bounded page of committed transcript and the current status."""

        def read(db):
            messages = [
                attachment_fields(dict(row) | step_fields(row["role"], row["tool"]))
                for row in db.execute(
                    """SELECT m.rowid AS seq,m.id,m.role,m.text,m.created_at,
                    m.delivery_id,m.state,m.tool,a.artifact_id,a.name,a.mime,a.size
                    FROM messages m LEFT JOIN message_attachment a ON a.message_id=m.id
                    WHERE m.conversation_id=? AND m.rowid>?
                    ORDER BY m.rowid LIMIT 128""",
                    (self.conversation_id, after),
                )
            ]
            status = db.execute("""SELECT status_id AS id,block,blocked_at,blocked_event
                FROM main_thread_runner WHERE status_id IS NOT NULL""").fetchone()
            return messages, dict(status) if status else None

        return await self._db(read)

    async def refuse_usage_retry(self, event):
        def write(db):
            row = db.execute(
                "SELECT notice FROM main_thread_usage_retries WHERE event_id=?",
                (event.id,),
            ).fetchone()
            _failure_reply(
                db,
                self.conversation_id,
                event.id,
                event.channel,
                row[0],
                "account_limit",
            )

        await self._db(write, write=True)

    async def active(self):
        return await self._db(_active)

    async def add_reaction(self, event_id, reaction) -> str:
        """Bind one tapback to `event_id`; its id. Raises ReplyRefused unless
        the event is an active iMessage event that a text started."""
        id = uuid4().hex

        def write(db):
            _reply_target(db, event_id)
            db.execute(
                "INSERT INTO main_thread_reactions(id,event_id,reaction) VALUES(?,?,?)",
                (id, event_id, reaction),
            )
            return id

        return await self._db(write, write=True)

    async def claim_next(self):
        """Claim the head of the queue. When the head is an iMessage text
        (not a tapback), all consecutive queued texts of its chat right behind
        it join its turn in the same transaction: one delivery, recorded here,
        so a restart resumes the same set."""

        def write(db):
            if active := _active(db):
                return active
            row = db.execute(
                """UPDATE main_thread_events SET state='dispatching'
                WHERE seq=(SELECT seq FROM main_thread_events WHERE state='queued'
                           ORDER BY sent_at,seq LIMIT 1) AND state='queued'
                RETURNING id"""
            ).fetchone()
            if row is None:
                return None
            head = row[0]
            for event in _join_run(db, head):
                db.execute(
                    "UPDATE main_thread_events SET state='joined' WHERE id=?",
                    (event,),
                )
                db.execute("INSERT INTO main_thread_joins VALUES (?,?)", (event, head))
            return _active(db)

        return await self._db(write, write=True)

    async def will_join(self, event_id: str) -> bool:
        """True if `event_id` is already joined to a turn, or is queued in the
        contiguous same-chat non-tapback run behind the oldest queued iMessage
        text head while no event is active. Read-only, in one transaction."""

        def read(db):
            if db.execute(
                "SELECT 1 FROM main_thread_joins WHERE event_id=?", (event_id,)
            ).fetchone():
                return True
            if _active(db) is not None:
                return False
            head = db.execute(
                """SELECT id FROM main_thread_events WHERE state='queued'
                ORDER BY sent_at,seq LIMIT 1"""
            ).fetchone()
            if head is None or head[0] == event_id:
                return False
            return event_id in _join_run(db, head[0])

        return await self._db(read)

    async def cancel(self, event_id, *, channel, external_thread=None, expect):
        """Cancel a queued event or durably request an abort of the active one.

        Web is the trusted surface: it may stop any event. iMessage may stop only
        events of its own thread. An unknown or out-of-scope event returns False.
        `expect` keeps a cancel from turning into an abort: a state mismatch
        raises StopRefused. A web abort request replaces an iMessage one.
        """
        if channel not in ("web", "imessage") or expect not in ("queued", "running"):
            raise ValueError("Invalid stop request.")
        if channel == "imessage" and not external_thread:
            raise ValueError("An iMessage stop needs its thread.")

        def write(db):
            row = db.execute(
                "SELECT state,channel,external_thread FROM main_thread_events WHERE id=?",
                (event_id,),
            ).fetchone()
            if row is None or (
                channel != "web"
                and (row["channel"], row["external_thread"])
                != (channel, external_thread)
            ):
                return False
            if expect == "queued":
                if row["state"] != "queued":
                    raise StopRefused("not_queued")
                _transition(db, event_id, "cancelled", "cancelled_before_send", channel)
                return True
            # A joined text is part of its head's turn: stopping it stops that turn.
            head = _head(db, event_id) if row["state"] == "joined" else event_id
            return _abort(db, head, channel)

        return await self._db(write, write=True)

    async def queue(self):
        """The active event and the waiting events in dispatch order."""

        def read(db):
            items = [
                dict(row)
                for row in db.execute(
                    """SELECT e.id AS event_id,e.channel,e.state,
                    substr(e.text,1,120) AS preview,e.sent_at,
                    a.event_id IS NOT NULL AS abort_requested,
                    substr(e.external_message_id,1,?)=? AS tapback
                FROM main_thread_events e LEFT JOIN main_thread_aborts a ON a.event_id=e.id
                WHERE e.state IN ('queued','dispatching','running')
                ORDER BY e.state='queued',e.sent_at,e.seq""",
                    (len(EVENT_PREFIX), EVENT_PREFIX),
                )
            ]
            active = None
            queued = []
            for item in items:
                item["abort_requested"] = bool(item["abort_requested"])
                item["tapback"] = bool(item["tapback"])
                if item["state"] == "queued":
                    item["position"] = len(queued) + 1
                    queued.append(item)
                else:
                    item["position"] = None
                    active = item
            return {"queue": queued, "active": active}

        return await self._db(read)

    async def dispatch_queue(self):
        """Queued events in dispatch order, with channel thread for hold grouping.

        Internal to the runner and channel hold check; never returned to the web API.
        """

        def read(db):
            items = []
            for position, row in enumerate(
                db.execute(
                    """SELECT e.id AS event_id,e.channel,e.external_thread,e.state,
                    substr(e.text,1,120) AS preview,e.sent_at,
                    a.event_id IS NOT NULL AS abort_requested,
                    substr(e.external_message_id,1,?)=? AS tapback
                FROM main_thread_events e LEFT JOIN main_thread_aborts a ON a.event_id=e.id
                WHERE e.state='queued'
                ORDER BY e.sent_at,e.seq""",
                    (len(EVENT_PREFIX), EVENT_PREFIX),
                ),
                start=1,
            ):
                item = dict(row)
                item["abort_requested"] = bool(item["abort_requested"])
                item["tapback"] = bool(item["tapback"])
                item["position"] = position
                items.append(item)
            return items

        return await self._db(read)

    async def last_web_stop(self):
        row = await self._db(
            lambda db: db.execute(
                """SELECT e.id AS event_id,e.channel,t.reason,t.requested_by
                FROM main_thread_terminals t JOIN main_thread_events e ON e.id=t.event_id
                WHERE e.channel='imessage' AND t.reason='user_stop' AND t.requested_by='web'
                ORDER BY t.rowid DESC LIMIT 1"""
            ).fetchone()
        )
        return dict(row) if row else None

    async def ended(self, event_id):
        """How an event ended, and which channel's stop request ended it."""
        row = await self._db(
            lambda db: db.execute(
                """SELECT e.id AS event_id,e.channel,t.reason,t.requested_by
                FROM main_thread_terminals t JOIN main_thread_events e ON e.id=t.event_id
                WHERE t.event_id=?""",
                (event_id,),
            ).fetchone()
        )
        return dict(row) if row else None

    async def abort_requested(self, event_id):
        return await self._db(
            lambda db: bool(
                db.execute(
                    "SELECT 1 FROM main_thread_aborts WHERE event_id=?", (event_id,)
                ).fetchone()
            )
        )

    async def transition(self, event_id, state, reason=None):
        await self._db(lambda db: _transition(db, event_id, state, reason), write=True)

    async def project(self, session, cursor, turns, next_cursor):
        """Commit replayed turns and the cursor after them, in one transaction."""

        def write(db):
            row = db.execute("""SELECT r.cursor,c.zeta_session FROM main_thread_runner r
                JOIN main_thread m USING(singleton) JOIN conversations c ON c.id=m.conversation_id""").fetchone()
            if tuple(row) != (cursor, session):
                raise ThreadInvariant("stale replay checkpoint")
            for turn in turns:
                _project_turn(db, self.conversation_id, session, turn)
            db.execute(
                "UPDATE main_thread_runner SET cursor=?,phase='subscribed'",
                (next_cursor,),
            )

        return await self._db(write, write=True)

    # Dormant NM-283 S2 transaction helpers: directly unit-tested here and
    # unreachable from production control flow until Slice 4 activation.

    async def reserve_steer(self, head_id: str) -> Steer | None:
        """Atomically reserve the first consecutive queued same-chat non-tapback
        text behind active iMessage `head_id` as a `steering` source."""

        def write(db):
            head = db.execute(
                """SELECT id,state,channel,external_thread,external_message_id
                FROM main_thread_events WHERE id=?""",
                (head_id,),
            ).fetchone()
            if (
                head is None
                or head["state"] not in ("dispatching", "running")
                or head["channel"] != "imessage"
                or head["external_message_id"].startswith(EVENT_PREFIX)
            ):
                return None
            if _stop_requester(db, head_id) is not None:
                return None
            candidate = db.execute(
                """SELECT id,channel,external_thread,external_message_id
                FROM main_thread_events WHERE state='queued'
                ORDER BY sent_at,seq LIMIT 1"""
            ).fetchone()
            if candidate is None:
                return None
            if (candidate["channel"], candidate["external_thread"]) != (
                head["channel"],
                head["external_thread"],
            ) or candidate["external_message_id"].startswith(EVENT_PREFIX):
                return None
            # A source previously offered and dropped is never re-steered, and
            # later queued texts must not jump ahead of it.
            if db.execute(
                "SELECT 1 FROM main_thread_steers WHERE event_id=?",
                (candidate["id"],),
            ).fetchone():
                return None
            updated = db.execute(
                "UPDATE main_thread_events SET state='steering' WHERE id=? AND state='queued'",
                (candidate["id"],),
            )
            if updated.rowcount != 1:
                raise ThreadInvariant("failed to reserve steer source")
            delivery_id = _steer_delivery_id(candidate["id"])
            created_at = now()
            db.execute(
                """INSERT INTO main_thread_steers
                (event_id,head_id,delivery_id,state,outcome,reason,created_at,settled_at,projected_at)
                VALUES (?,?,?,'reserved',NULL,NULL,?,NULL,NULL)""",
                (candidate["id"], head_id, delivery_id, created_at),
            )
            return Steer(
                event_id=candidate["id"],
                head_id=head_id,
                delivery_id=delivery_id,
                state="reserved",
                outcome=None,
                reason=None,
                created_at=created_at,
                settled_at=None,
                projected_at=None,
            )

        return await self._db(write, write=True)

    async def mark_steer_queued(self, event_id: str) -> Steer:
        """Record valid zeta acceptance for a reserved steer."""

        def write(db):
            steer = _steer_by_event(db, event_id)
            if steer is None:
                raise ThreadInvariant("unknown steer")
            if steer.state == "queued":
                return steer
            if steer.state != "reserved":
                raise ThreadInvariant("illegal steer transition")
            db.execute(
                "UPDATE main_thread_steers SET state='queued' WHERE event_id=? AND state='reserved'",
                (event_id,),
            )
            return _steer_by_event(db, event_id)

        return await self._db(write, write=True)

    async def settle_steer_delivered(self, event_id: str) -> Steer:
        """Atomically record delivered steer outcome, move source to `joined`,
        and insert `main_thread_joins` while retaining `main_thread_steers`."""

        def write(db):
            steer = _steer_by_event(db, event_id)
            if steer is None:
                raise ThreadInvariant("unknown steer")
            if steer.state in ("delivered", "projected"):
                return steer
            if steer.state not in ("reserved", "queued"):
                raise ThreadInvariant("illegal steer transition")
            head_row = db.execute(
                "SELECT state FROM main_thread_events WHERE id=?", (steer.head_id,)
            ).fetchone()
            if head_row is None or head_row["state"] not in ("dispatching", "running"):
                raise ThreadInvariant("steer head is not active")
            updated = db.execute(
                "UPDATE main_thread_events SET state='joined' WHERE id=? AND state='steering'",
                (event_id,),
            )
            if updated.rowcount != 1:
                raise ThreadInvariant("steer source not in steering state")
            db.execute(
                "INSERT OR IGNORE INTO main_thread_joins(event_id,head_id) VALUES (?,?)",
                (event_id, steer.head_id),
            )
            db.execute(
                """UPDATE main_thread_steers
                SET state='delivered',outcome='delivered',settled_at=coalesce(settled_at,?)
                WHERE event_id=?""",
                (now(), event_id),
            )
            return _steer_by_event(db, event_id)

        return await self._db(write, write=True)

    async def settle_steer_dropped(
        self,
        event_id: str,
        *,
        status: Literal["unknown", "dropped"] = "dropped",
        reason: str | None = None,
    ) -> Steer:
        """Settle a non-delivered steer. Without a durable stop on its head,
        returns the source to `queued` with `state='dropped'`; with a durable
        stop on its head, cancels it directly without fallback."""
        if status not in ("unknown", "dropped"):
            raise ValueError("Invalid steer drop status.")

        def write(db):
            steer = _steer_by_event(db, event_id)
            if steer is None:
                raise ThreadInvariant("unknown steer")
            requester = _stop_requester(db, steer.head_id)
            if requester is not None:
                return _cancel_steer_under_stop(
                    db, steer, requester, status=status, reason=reason
                )
            if steer.state == "dropped":
                return steer
            if steer.state not in ("reserved", "queued"):
                raise ThreadInvariant("illegal steer transition")
            updated = db.execute(
                "UPDATE main_thread_events SET state='queued' WHERE id=? AND state='steering'",
                (event_id,),
            )
            if updated.rowcount != 1:
                raise ThreadInvariant("steer source not in steering state")
            final_reason = status if reason is None else reason
            db.execute(
                """UPDATE main_thread_steers
                SET state='dropped',outcome='dropped',reason=?,settled_at=coalesce(settled_at,?)
                WHERE event_id=?""",
                (final_reason, now(), event_id),
            )
            return _steer_by_event(db, event_id)

        return await self._db(write, write=True)

    async def cancel_stopped_steer(
        self,
        event_id: str,
        *,
        status: Literal["unknown", "dropped"] = "unknown",
        reason: str | None = None,
    ) -> Steer:
        """Durably cancel an unread or awaiting-fallback steer under a stopped
        logical head. Never restores the source event to `queued`."""
        if status not in ("unknown", "dropped"):
            raise ValueError("Invalid steer stop status.")

        def write(db):
            steer = _steer_by_event(db, event_id)
            if steer is None:
                raise ThreadInvariant("unknown steer")
            requester = _stop_requester(db, steer.head_id)
            if requester is None:
                raise ThreadInvariant("steer head has no stop request")
            return _cancel_steer_under_stop(
                db, steer, requester, status=status, reason=reason
            )

        return await self._db(write, write=True)

    async def mark_steers_projected(self, head_id: str) -> tuple[Steer, ...]:
        """Mark delivered steer rows for `head_id` as projected."""

        def write(db):
            db.execute(
                """UPDATE main_thread_steers
                SET state='projected',projected_at=coalesce(projected_at,?)
                WHERE head_id=? AND state='delivered'""",
                (now(), head_id),
            )
            return _steers_for_head(db, head_id)

        return await self._db(write, write=True)

    async def steers_for_head(self, head_id: str) -> tuple[Steer, ...]:
        """Read all steer mappings owned by `head_id` in reservation order."""
        return await self._db(lambda db: _steers_for_head(db, head_id))

    async def request_stop(
        self,
        event_id: str,
        *,
        channel: Literal["web", "imessage"],
        external_thread: str | None = None,
    ) -> StopRequest | None:
        """Map an active head, joined source, or hidden `steering` source to its
        logical head, write or upgrade its abort row, and return the head plus
        all steer rows mapped to it in one transaction."""
        if channel not in ("web", "imessage"):
            raise ValueError("Invalid stop channel.")
        if channel == "imessage" and not external_thread:
            raise ValueError("An iMessage stop needs its thread.")

        def write(db):
            row = db.execute(
                "SELECT id,state,channel,external_thread FROM main_thread_events WHERE id=?",
                (event_id,),
            ).fetchone()
            if row is None or (
                channel != "web"
                and (row["channel"], row["external_thread"])
                != (channel, external_thread)
            ):
                return None
            head_id = _logical_head_for_stop(db, event_id, row["state"])
            head_row = db.execute(
                "SELECT id,state,channel,external_thread FROM main_thread_events WHERE id=?",
                (head_id,),
            ).fetchone()
            if head_row is None or (
                channel != "web"
                and (head_row["channel"], head_row["external_thread"])
                != (channel, external_thread)
            ):
                return None
            _abort(db, head_id, channel)
            requested_by = _stop_requester(db, head_id)
            return StopRequest(
                head_id=head_id,
                requested_by=requested_by,
                steers=_steers_for_head(db, head_id),
            )

        return await self._db(write, write=True)

    async def stop_chat(self, external_thread: str) -> ChatStop:
        """Atomically stop an iMessage chat: durably request stop for each
        matching active logical head (including heads discoverable through
        hidden `steering` or `joined` sources) and cancel ordinary queued events
        in that chat."""
        if not isinstance(external_thread, str) or not external_thread:
            raise ValueError("An iMessage stop needs its thread.")

        def write(db):
            head_rows = db.execute(
                """SELECT id,seq FROM (
                    SELECT h.id,h.seq
                    FROM main_thread_events h
                    WHERE h.state IN ('dispatching','running')
                      AND h.channel='imessage' AND h.external_thread=?
                    UNION
                    SELECT h.id,h.seq
                    FROM main_thread_steers s
                    JOIN main_thread_events e ON e.id=s.event_id
                    JOIN main_thread_events h ON h.id=s.head_id
                    WHERE e.state='steering'
                      AND e.channel='imessage' AND e.external_thread=?
                      AND h.state IN ('dispatching','running')
                      AND h.channel='imessage' AND h.external_thread=?
                    UNION
                    SELECT h.id,h.seq
                    FROM main_thread_joins j
                    JOIN main_thread_events e ON e.id=j.event_id
                    JOIN main_thread_events h ON h.id=j.head_id
                    WHERE e.state='joined'
                      AND e.channel='imessage' AND e.external_thread=?
                      AND h.state IN ('dispatching','running')
                      AND h.channel='imessage' AND h.external_thread=?
                ) ORDER BY seq""",
                (
                    external_thread,
                    external_thread,
                    external_thread,
                    external_thread,
                    external_thread,
                ),
            ).fetchall()
            stopped_head_ids = [row["id"] for row in head_rows]
            stopped_heads = []
            for head_id in stopped_head_ids:
                _abort(db, head_id, "imessage")
                stopped_heads.append(
                    StopRequest(
                        head_id=head_id,
                        requested_by=_stop_requester(db, head_id),
                        steers=_steers_for_head(db, head_id),
                    )
                )
            stopped_set = set(stopped_head_ids)
            cancelled_queued = []
            for row in db.execute(
                """SELECT e.id,s.head_id AS steer_head
                FROM main_thread_events e
                LEFT JOIN main_thread_steers s ON s.event_id=e.id
                WHERE e.state='queued'
                  AND e.channel='imessage' AND e.external_thread=?
                ORDER BY e.sent_at,e.seq""",
                (external_thread,),
            ):
                # A dropped steer whose logical head is being stopped stays
                # owned by that stopped head for user_stop reconciliation.
                if row["steer_head"] in stopped_set:
                    continue
                _transition(
                    db, row["id"], "cancelled", "cancelled_before_send", "imessage"
                )
                cancelled_queued.append(row["id"])
            return ChatStop(
                cancelled_queued=tuple(cancelled_queued),
                stopped_heads=tuple(stopped_heads),
            )

        return await self._db(write, write=True)

    async def add_held_message(
        self, text: str, reply_to: str | None, attachments: Sequence[Mapping]
    ) -> str:
        """Prospective aggregate-checked held `message()` insert for an active
        iMessage head. Refuses atomically (writing no message, hold, or media
        row) if per-call or aggregate provider limits are exceeded."""
        id = uuid4().hex

        def write(db):
            target = None if reply_to is None else _reply_to(db, reply_to)
            active = _active(db)
            if active is None or active.channel != "imessage":
                raise ThreadInvariant("held message requires an active iMessage head")
            existing_texts = [
                row["text"]
                for row in db.execute(
                    """SELECT m.text
                    FROM main_thread_message_holds h
                    JOIN main_thread_messages m ON m.id=h.message_id
                    WHERE h.head_id=?
                    ORDER BY m.seq""",
                    (active.id,),
                )
            ]
            existing_media = db.execute(
                """SELECT COUNT(*)
                FROM main_thread_message_media a
                JOIN main_thread_message_holds h ON h.message_id=a.message_id
                WHERE h.head_id=?""",
                (active.id,),
            ).fetchone()[0]
            if code := aggregate_refusal(
                existing_texts, text, existing_media, len(attachments)
            ):
                raise ReplyRefused(code)
            db.execute(
                """INSERT INTO main_thread_messages(id,text,reply_to,event_id,created_at)
                VALUES (?,?,?,?,?)""",
                (id, text, target, active.id, now()),
            )
            db.execute(
                "INSERT INTO main_thread_message_holds(message_id,head_id) VALUES (?,?)",
                (id, active.id),
            )
            for fields in attachments:
                db.execute(
                    """INSERT INTO main_thread_message_media
                    (id,message_id,artifact_id,name,mime,size) VALUES (?,?,?,?,?,?)""",
                    (
                        uuid4().hex,
                        id,
                        fields["artifact_id"],
                        fields["name"],
                        fields["mime"],
                        fields["size"],
                    ),
                )
            return id

        return await self._db(write, write=True)

    async def drop_held_release(self, head_id: str) -> ReplyRelease | None:
        """Atomically record a dropped acknowledged release for `head_id` (if it
        has held messages or an open release) and acknowledge every held source
        message and media row in the same transaction."""
        return await self._db(lambda db: _drop_held_release(db, head_id), write=True)

    async def ack_reply_release(
        self, release_id: str, *, outcome: Literal["sent", "dropped"]
    ) -> ReplyRelease | None:
        """Atomically set `outcome` and `acknowledged_at` on `release_id` and
        acknowledge every held source message and media row in one transaction."""
        if outcome not in ("sent", "dropped"):
            raise ValueError("Invalid reply release outcome.")

        def write(db):
            row = db.execute(
                """SELECT id,head_id,reply_to,released_at,outcome,acknowledged_at
                FROM main_thread_reply_releases WHERE id=?""",
                (release_id,),
            ).fetchone()
            if row is None:
                return None
            if row["outcome"] is not None and row["outcome"] != outcome:
                raise ThreadInvariant("conflicting reply release outcome")
            ack_at = row["acknowledged_at"] or now()
            db.execute(
                """UPDATE main_thread_reply_releases
                SET outcome=?,acknowledged_at=coalesce(acknowledged_at,?)
                WHERE id=?""",
                (outcome, ack_at, release_id),
            )
            _ack_held_sources(db, row["head_id"], ack_at)
            updated = db.execute(
                """SELECT id,head_id,reply_to,released_at,outcome,acknowledged_at
                FROM main_thread_reply_releases WHERE id=?""",
                (release_id,),
            ).fetchone()
            return _release_row(updated)

        return await self._db(write, write=True)

    async def finalize_stopped_head(self, head_id: str) -> ReplyRelease | None:
        """Atomically commit a logical head's `user_stop` terminal, propagate
        the stop terminal to all joined (including delivered-steer) sources,
        delete its abort row, and drop+acknowledge any held messages/media."""

        def write(db):
            requester = _stop_requester(db, head_id)
            if requester is None:
                raise ThreadInvariant("stop not requested for head")
            steers = _steers_for_head(db, head_id)
            for steer in steers:
                if steer.state in ("reserved", "queued"):
                    raise ThreadInvariant("unreconciled steer remains")
                if steer.state == "dropped":
                    ev = db.execute(
                        "SELECT state FROM main_thread_events WHERE id=?",
                        (steer.event_id,),
                    ).fetchone()
                    if ev is not None and ev["state"] == "queued":
                        raise ThreadInvariant("unreconciled dropped steer remains")
                if steer.state in ("delivered", "projected"):
                    joined = db.execute(
                        "SELECT head_id FROM main_thread_joins WHERE event_id=?",
                        (steer.event_id,),
                    ).fetchone()
                    if joined is None or joined["head_id"] != head_id:
                        raise ThreadInvariant("delivered steer missing join row")
            # Keep already-cancelled mapped steers aligned with the final
            # persisted requester (e.g. when web upgraded an iMessage stop).
            db.execute(
                """UPDATE main_thread_terminals
                SET requested_by=?
                WHERE reason='user_stop'
                  AND event_id IN (
                      SELECT event_id FROM main_thread_steers
                      WHERE head_id=? AND state='cancelled'
                  )""",
                (requester, head_id),
            )
            _transition(db, head_id, "cancelled", "user_stop", requester)
            return _drop_held_release(db, head_id)

        return await self._db(write, write=True)

    # Dormant NM-283 S3 release, composite-projection, stop-plan, and
    # release-aware outbox helpers (unreachable from production until S4).

    async def stop_plan(self, head_id: str) -> StopPlan | None:
        """Read-only durable ownership view for stopping `head_id`."""
        return await self._db(lambda db: _stop_plan(db, head_id))

    async def create_reply_release(self, head_id: str) -> ReplyRelease | None:
        """Idempotently create one deterministic reply release for `head_id`'s
        held messages in `main_thread_messages.seq` order, or None if none exist."""
        return await self._db(lambda db: _create_reply_release(db, head_id), write=True)

    async def project_composite(self, session, cursor, turns, next_cursor):
        """Atomically commit replayed turns (including composite steer chains),
        create or drop any held reply release, mark delivered steers projected,
        and advance the replay cursor."""

        def write(db):
            row = db.execute("""SELECT r.cursor,c.zeta_session FROM main_thread_runner r
                JOIN main_thread m USING(singleton) JOIN conversations c ON c.id=m.conversation_id""").fetchone()
            if tuple(row) != (cursor, session):
                raise ThreadInvariant("stale replay checkpoint")
            for turn in turns:
                _project_turn_composite(db, self.conversation_id, session, turn)
            db.execute(
                "UPDATE main_thread_runner SET cursor=?,phase='subscribed'",
                (next_cursor,),
            )

        return await self._db(write, write=True)

    async def next_outbound_with_releases(self, channel: Channel) -> Outbound | None:
        """Release-aware outbox read: excludes held source rows/media, surfaces
        each unacknowledged reply release as one Outbound bundle, and preserves
        legacy unheld messages/media/notices/reactions unchanged."""
        if channel != "imessage":
            return None
        return await asyncio.to_thread(_outbound_with_releases, "acked IS NULL", {})

    async def outbound_with_releases(
        self, channel: Channel, outbound_id: str
    ) -> Outbound | None:
        """Read one release-aware outbox item by id (acknowledged or not)."""
        if channel != "imessage":
            return None
        return await asyncio.to_thread(
            _outbound_with_releases, "id=:id", {"id": outbound_id}
        )


def aggregate_refusal(
    existing_texts: Sequence[str],
    proposed_text: str,
    existing_media: int,
    proposed_media: int,
) -> str | None:
    """Validate prospective aggregate release limits for a held `message()` call.

    Returns an error code when refused, else None:
    - proposed text must be non-blank
    - per-call media ceiling: `proposed_media <= MAX_CALL_MEDIA` (10)
    - total provider parts: `1 + existing_media + proposed_media <= MAX_MESSAGE_PARTS`
      (one coalesced text part plus at most 99 media = 100 parts)
    - coalesced text UTF-16 code units:
      `utf16_units("\\n\\n".join([*existing_texts, proposed_text])) <= MAX_TEXT_UNITS`
    """
    if existing_media < 0 or proposed_media < 0:
        raise ValueError("Media counts must be non-negative.")
    if not isinstance(proposed_text, str) or not proposed_text.strip():
        return "empty_text"
    if proposed_media > MAX_CALL_MEDIA:
        return "too_many_attachments"
    if 1 + existing_media + proposed_media > MAX_MESSAGE_PARTS:
        return "reply_too_many_parts"
    combined = join_reply_texts((*existing_texts, proposed_text))
    if utf16_units(combined) > MAX_TEXT_UNITS:
        return "reply_text_too_long"
    return None


def release_id_for_head(head_id: str) -> str:
    """Deterministic reply release id keyed from the logical head."""
    return key("main-reply-release", head_id)


def assemble_reply_release(head_id: str, sources: Sequence[HeldSource]) -> ReplyBundle:
    """Pure immutable construction of one coalesced reply bundle from held
    `message()` source rows in `main_thread_messages.seq` order.

    Enforces the exact provider UTF-16 and part-count aggregate contract:
    - coalesced text is `join_reply_texts([s.text for s in sources])`
    - `utf16_units(text) <= MAX_TEXT_UNITS`
    - `1 + len(media) <= MAX_MESSAGE_PARTS` (1 text + at most 99 media)
    - `reply_to` is the first non-null target in call order
    - media preserve source order and duplicates
    """
    if not sources:
        raise ThreadInvariant("no held messages for release")
    texts: list[str] = []
    media_items: list[Media] = []
    reply_to: str | None = None
    source_ids: list[str] = []
    for source in sources:
        if not isinstance(source.text, str) or not source.text.strip():
            raise ThreadInvariant("empty held message text")
        texts.append(source.text)
        source_ids.append(source.id)
        if reply_to is None and source.reply_to is not None:
            reply_to = source.reply_to
        media_items.extend(source.media)
    if 1 + len(media_items) > MAX_MESSAGE_PARTS:
        raise ThreadInvariant("reply parts exceed provider limit")
    text = join_reply_texts(texts)
    if utf16_units(text) > MAX_TEXT_UNITS:
        raise ThreadInvariant("reply text exceeds provider limit")
    return ReplyBundle(
        release_id=release_id_for_head(head_id),
        head_id=head_id,
        text=text,
        reply_to=reply_to,
        media=tuple(media_items),
        source_message_ids=tuple(source_ids),
    )


def _load_held_sources(db, head_id: str) -> tuple[HeldSource, ...]:
    sources: list[HeldSource] = []
    for row in db.execute(
        """SELECT m.id,m.text,m.reply_to
        FROM main_thread_message_holds h
        JOIN main_thread_messages m ON m.id=h.message_id
        WHERE h.head_id=?
        ORDER BY m.seq""",
        (head_id,),
    ):
        media_rows = tuple(
            Media(*file)
            for file in db.execute(
                """SELECT id,artifact_id,name,mime,size
                FROM main_thread_message_media
                WHERE message_id=?
                ORDER BY seq""",
                (row["id"],),
            )
        )
        sources.append(HeldSource(row["id"], row["text"], row["reply_to"], media_rows))
    return tuple(sources)


def _create_reply_release(db, head_id: str) -> ReplyRelease | None:
    expected_id = release_id_for_head(head_id)
    existing = db.execute(
        """SELECT id,head_id,reply_to,released_at,outcome,acknowledged_at
        FROM main_thread_reply_releases WHERE head_id=?""",
        (head_id,),
    ).fetchone()
    if existing is not None:
        if existing["id"] != expected_id:
            raise ThreadInvariant("conflicting reply release identity")
        return _release_row(existing)
    sources = _load_held_sources(db, head_id)
    if not sources:
        return None
    bundle = assemble_reply_release(head_id, sources)
    released_at = now()
    db.execute(
        """INSERT INTO main_thread_reply_releases
        (id,head_id,reply_to,released_at,outcome,acknowledged_at)
        VALUES (?,?,?,?,NULL,NULL)""",
        (bundle.release_id, head_id, bundle.reply_to, released_at),
    )
    row = db.execute(
        """SELECT id,head_id,reply_to,released_at,outcome,acknowledged_at
        FROM main_thread_reply_releases WHERE head_id=?""",
        (head_id,),
    ).fetchone()
    return _release_row(row)


def _stop_plan(db, head_id: str) -> StopPlan | None:
    head = db.execute(
        "SELECT id,delivery_id,state FROM main_thread_events WHERE id=?",
        (head_id,),
    ).fetchone()
    if head is None:
        return None
    steers = _steers_for_head(db, head_id)
    joined_ids = tuple(
        row["event_id"]
        for row in db.execute(
            """SELECT j.event_id
            FROM main_thread_joins j
            JOIN main_thread_events e ON e.id=j.event_id
            WHERE j.head_id=?
            ORDER BY e.sent_at,e.seq""",
            (head_id,),
        )
    )
    held_message_ids = tuple(
        row["message_id"]
        for row in db.execute(
            """SELECT h.message_id
            FROM main_thread_message_holds h
            JOIN main_thread_messages m ON m.id=h.message_id
            WHERE h.head_id=?
            ORDER BY m.seq""",
            (head_id,),
        )
    )
    awaiting_fallback_ids = tuple(
        row["event_id"]
        for row in db.execute(
            """SELECT s.event_id
            FROM main_thread_steers s
            JOIN main_thread_events e ON e.id=s.event_id
            WHERE s.head_id=? AND s.state='dropped' AND e.state='queued'
            ORDER BY s.rowid""",
            (head_id,),
        )
    )
    return StopPlan(
        head_id=head["id"],
        head_delivery_id=head["delivery_id"],
        head_state=head["state"],
        requested_by=_stop_requester(db, head_id),
        steers=steers,
        joined_ids=joined_ids,
        held_message_ids=held_message_ids,
        awaiting_fallback_ids=awaiting_fallback_ids,
    )


def _project_turn_composite(db, conversation, session, turn) -> None:
    _project_turn(db, conversation, session, turn)
    if not turn.delivery_id:
        return
    event = db.execute(
        """SELECT e.id,e.state
        FROM main_thread_events e LEFT JOIN main_thread_usage_retries r ON r.event_id=e.id
        WHERE e.delivery_id=? OR r.delivery_id=?""",
        (turn.delivery_id, turn.delivery_id),
    ).fetchone()
    if event is None or event["state"] not in ("completed", "failed", "cancelled"):
        return
    head_id = event["id"]
    if turn.terminal == "user_stop" and _stop_requester(db, head_id) is not None:
        _drop_held_release(db, head_id)
    else:
        _create_reply_release(db, head_id)
    db.execute(
        """UPDATE main_thread_steers
        SET state='projected',projected_at=coalesce(projected_at,?)
        WHERE head_id=? AND state='delivered'""",
        (now(), head_id),
    )


# Dormant NM-283 S3 release-aware outbox query (activated in S4).
_OUTBOX_WITH_RELEASES = """SELECT * FROM (
    SELECT o.id,o.event_id,e.external_thread,o.payload,e.format,e.verbosity,
        e.max_chunk_chars,NULL AS media,NULL AS artifact_id,NULL AS name,
        NULL AS mime,NULL AS size,r.reaction,
        CASE WHEN r.id IS NOT NULL THEN e.external_message_id END AS reply_to,
        NULL AS release_id,
        coalesce(o.created_at,'') AS at,0 AS rank,o.seq,o.acknowledged_at AS acked
    FROM main_thread_outbound o JOIN main_thread_events e ON e.id=o.event_id
    LEFT JOIN main_thread_reactions r ON r.id=o.reaction_id
    WHERE o.channel='imessage'
    UNION ALL
    SELECT m.id,NULL,NULL,m.text,:format,:verbosity,0,NULL,NULL,NULL,NULL,NULL,NULL,
        m.reply_to,NULL,m.created_at,0,m.seq,m.acknowledged_at
    FROM main_thread_messages m
    WHERE NOT EXISTS (
        SELECT 1 FROM main_thread_message_holds h WHERE h.message_id=m.id
    )
    UNION ALL
    SELECT a.id,NULL,NULL,'attached '||a.name,:format,:verbosity,0,a.id,
        a.artifact_id,a.name,a.mime,a.size,NULL,m.reply_to,NULL,m.created_at,1,a.seq,
        a.acknowledged_at
    FROM main_thread_message_media a JOIN main_thread_messages m ON m.id=a.message_id
    WHERE NOT EXISTS (
        SELECT 1 FROM main_thread_message_holds h WHERE h.message_id=a.message_id
    )
    UNION ALL
    SELECT rel.id,rel.head_id,e.external_thread,'',:format,:verbosity,0,
        NULL,NULL,NULL,NULL,NULL,NULL,rel.reply_to,rel.id,
        rel.released_at,0,rel.rowid,rel.acknowledged_at
    FROM main_thread_reply_releases rel
    JOIN main_thread_events e ON e.id=rel.head_id
) WHERE {where} ORDER BY at,rank,seq LIMIT 1"""


def _outbound_with_releases(where, params) -> Outbound | None:
    """Release-aware outbox loader: coalesces released held calls into one
    Outbound bundle while preserving unheld legacy rows unchanged."""
    with closing(connect("agent")) as db, transaction(db):
        row = db.execute(
            _OUTBOX_WITH_RELEASES.format(where=where),
            params
            | {
                "format": MESSAGE_PRESENTATION.format,
                "verbosity": MESSAGE_PRESENTATION.verbosity,
            },
        ).fetchone()
        if row is None:
            return None
        presentation = Presentation(
            format=row["format"],
            verbosity=row["verbosity"],
            max_chunk_chars=row["max_chunk_chars"],
        )
        if row["release_id"] is not None:
            sources = _load_held_sources(db, row["event_id"])
            bundle = assemble_reply_release(row["event_id"], sources)
            return Outbound(
                row["id"],
                row["event_id"],
                row["external_thread"],
                bundle.text,
                presentation,
                None,
                None,
                row["reply_to"],
                release_id=bundle.release_id,
                release_media=bundle.media,
            )
        return Outbound(
            *row[:4],
            presentation,
            Media(*row[7:12]) if row["media"] else None,
            row["reaction"],
            row["reply_to"],
        )


def _steer_delivery_id(event_id: str) -> str:
    """Stable UUID derived once per steer source event, distinct from event.delivery_id."""
    return str(uuid5(NAMESPACE_URL, f"neenmachine:main-steer:{event_id}"))


def _steer_row(row) -> Steer:
    return Steer(
        event_id=row["event_id"],
        head_id=row["head_id"],
        delivery_id=row["delivery_id"],
        state=row["state"],
        outcome=row["outcome"],
        reason=row["reason"],
        created_at=row["created_at"],
        settled_at=row["settled_at"],
        projected_at=row["projected_at"],
    )


def _steer_by_event(db, event_id: str) -> Steer | None:
    row = db.execute(
        """SELECT event_id,head_id,delivery_id,state,outcome,reason,
            created_at,settled_at,projected_at
        FROM main_thread_steers WHERE event_id=?""",
        (event_id,),
    ).fetchone()
    return None if row is None else _steer_row(row)


def _steers_for_head(db, head_id: str) -> tuple[Steer, ...]:
    return tuple(
        _steer_row(row)
        for row in db.execute(
            """SELECT event_id,head_id,delivery_id,state,outcome,reason,
                created_at,settled_at,projected_at
            FROM main_thread_steers WHERE head_id=? ORDER BY rowid""",
            (head_id,),
        )
    )


def _release_row(row) -> ReplyRelease:
    return ReplyRelease(
        id=row["id"],
        head_id=row["head_id"],
        reply_to=row["reply_to"],
        released_at=row["released_at"],
        outcome=row["outcome"],
        acknowledged_at=row["acknowledged_at"],
    )


def _logical_head_for_stop(db, event_id: str, state: str) -> str:
    if state in ("dispatching", "running"):
        return event_id
    if state == "joined":
        row = db.execute(
            "SELECT head_id FROM main_thread_joins WHERE event_id=?", (event_id,)
        ).fetchone()
        if row is None:
            raise ThreadInvariant("joined event missing head mapping")
        return row["head_id"]
    if state == "steering":
        row = db.execute(
            "SELECT head_id FROM main_thread_steers WHERE event_id=?", (event_id,)
        ).fetchone()
        if row is None:
            raise ThreadInvariant("steering event missing head mapping")
        return row["head_id"]
    raise StopRefused("not_running")


def _cancel_steer_under_stop(
    db,
    steer: Steer,
    requester: str,
    *,
    status: Literal["unknown", "dropped"],
    reason: str | None,
) -> Steer:
    if steer.state == "cancelled":
        if requester == "web":
            db.execute(
                """UPDATE main_thread_terminals SET requested_by='web'
                WHERE event_id=? AND reason='user_stop'""",
                (steer.event_id,),
            )
        return steer
    if steer.state in ("delivered", "projected"):
        raise ThreadInvariant("delivered steer inherits head terminal via join")
    if steer.state in ("reserved", "queued"):
        expected_event_state = "steering"
        outcome = "dropped" if status == "dropped" else None
        final_reason = status if reason is None else reason
    elif steer.state == "dropped":
        expected_event_state = "queued"
        outcome = "dropped"
        final_reason = reason if reason is not None else (steer.reason or status)
    else:
        raise ThreadInvariant("illegal steer stop cancellation")
    updated = db.execute(
        "UPDATE main_thread_events SET state='cancelled' WHERE id=? AND state=?",
        (steer.event_id, expected_event_state),
    )
    if updated.rowcount != 1:
        raise ThreadInvariant("steer source not in expected state for stop cancel")
    db.execute(
        "INSERT INTO main_thread_terminals(event_id,reason,requested_by) VALUES (?,?,?)",
        (steer.event_id, "user_stop", requester),
    )
    db.execute(
        """UPDATE main_thread_steers
        SET state='cancelled',outcome=?,reason=?,settled_at=coalesce(settled_at,?)
        WHERE event_id=?""",
        (outcome, final_reason, now(), steer.event_id),
    )
    return _steer_by_event(db, steer.event_id)


def _ack_held_sources(db, head_id: str, ack_at: str) -> None:
    db.execute(
        """UPDATE main_thread_messages
        SET acknowledged_at=coalesce(acknowledged_at,?)
        WHERE id IN (
            SELECT message_id FROM main_thread_message_holds WHERE head_id=?
        )""",
        (ack_at, head_id),
    )
    db.execute(
        """UPDATE main_thread_message_media
        SET acknowledged_at=coalesce(acknowledged_at,?)
        WHERE message_id IN (
            SELECT message_id FROM main_thread_message_holds WHERE head_id=?
        )""",
        (ack_at, head_id),
    )


def _drop_held_release(db, head_id: str) -> ReplyRelease | None:
    has_holds = db.execute(
        "SELECT 1 FROM main_thread_message_holds WHERE head_id=? LIMIT 1",
        (head_id,),
    ).fetchone()
    existing = db.execute(
        """SELECT id,head_id,reply_to,released_at,outcome,acknowledged_at
        FROM main_thread_reply_releases WHERE head_id=?""",
        (head_id,),
    ).fetchone()
    if has_holds is None and existing is None:
        return None
    if existing is not None:
        if existing["outcome"] == "sent":
            raise ThreadInvariant("cannot drop an already sent reply release")
        ack_at = existing["acknowledged_at"] or now()
        db.execute(
            """UPDATE main_thread_reply_releases
            SET outcome='dropped',acknowledged_at=coalesce(acknowledged_at,?)
            WHERE head_id=?""",
            (ack_at, head_id),
        )
    else:
        ack_at = now()
        reply_row = db.execute(
            """SELECT m.reply_to
            FROM main_thread_message_holds h
            JOIN main_thread_messages m ON m.id=h.message_id
            WHERE h.head_id=? AND m.reply_to IS NOT NULL
            ORDER BY m.seq LIMIT 1""",
            (head_id,),
        ).fetchone()
        db.execute(
            """INSERT INTO main_thread_reply_releases
            (id,head_id,reply_to,released_at,outcome,acknowledged_at)
            VALUES (?,?,?,?,'dropped',?)""",
            (
                release_id_for_head(head_id),
                head_id,
                reply_row["reply_to"] if reply_row else None,
                ack_at,
                ack_at,
            ),
        )
    _ack_held_sources(db, head_id, ack_at)
    row = db.execute(
        """SELECT id,head_id,reply_to,released_at,outcome,acknowledged_at
        FROM main_thread_reply_releases WHERE head_id=?""",
        (head_id,),
    ).fetchone()
    return _release_row(row)


def _active(db):
    row = db.execute(
        f"""SELECT {_DELIVERY} FROM main_thread_events
        WHERE state IN ('dispatching','running')"""
    ).fetchone()
    if row is None:
        return None
    event = Delivery(*row)
    retry = db.execute(
        "SELECT delivery_id,alternative FROM main_thread_usage_retries WHERE event_id=?",
        (event.id,),
    ).fetchone()
    if retry:
        event = replace(event, delivery_id=retry[0], alternative=retry[1])
    joined = _joined(db, event.id)
    if not joined:
        return event
    # Each text on its own line with its send time: separate messages, in order.
    texts = [(event.sent_at, event.text), *((r["sent_at"], r["text"]) for r in joined)]
    return replace(
        event,
        text="\n".join(f"[{sent}] {text}" for sent, text in texts),
        joined=tuple((r["id"], r["sent_at"]) for r in joined),
    )


def _joined(db, head):
    return db.execute(
        """SELECT e.id,e.sent_at,e.text,e.delivery_id FROM main_thread_joins j
        JOIN main_thread_events e ON e.id=j.event_id WHERE j.head_id=?
        ORDER BY e.sent_at,e.seq""",
        (head,),
    ).fetchall()


def _join_run(db, head):
    """The queued texts of `head`'s chat right behind it in dispatch order, up
    to the first other event: a web event, another chat, or a tapback is never
    joined, and a tapback head joins nothing."""
    route = db.execute(
        "SELECT channel,external_thread,external_message_id FROM main_thread_events"
        " WHERE id=?",
        (head,),
    ).fetchone()
    run = []
    if (
        route is None
        or route["channel"] != "imessage"
        or route["external_message_id"].startswith(EVENT_PREFIX)
    ):
        return run
    for row in db.execute(
        """SELECT id,channel,external_thread,external_message_id
        FROM main_thread_events WHERE state='queued' AND id<>? ORDER BY sent_at,seq""",
        (head,),
    ):
        same_chat = (row["channel"], row["external_thread"]) == (
            route["channel"],
            route["external_thread"],
        )
        if not same_chat or row["external_message_id"].startswith(EVENT_PREFIX):
            break
        run.append(row["id"])
    return run


def _head(db, event):
    return db.execute(
        "SELECT head_id FROM main_thread_joins WHERE event_id=?", (event,)
    ).fetchone()[0]


def _abort(db, event, channel):
    if db.execute(
        "SELECT state FROM main_thread_events WHERE id=?", (event,)
    ).fetchone()[0] not in ("dispatching", "running"):
        raise StopRefused("not_running")
    db.execute(
        """INSERT INTO main_thread_aborts(event_id,requested_by) VALUES (?,?)
        ON CONFLICT(event_id) DO UPDATE SET requested_by='web'
        WHERE excluded.requested_by='web'""",
        (event, channel),
    )
    return True


def _transition(db, event, target, reason, requested_by=None):
    row = db.execute(
        """SELECT state,reason FROM main_thread_events LEFT JOIN main_thread_terminals
        ON event_id=id WHERE id=?""",
        (event,),
    ).fetchone()
    if row and tuple(row) == (target, reason):
        return
    allowed = {
        ("queued", "cancelled"),
        ("dispatching", "cancelled"),
        ("dispatching", "failed"),
        ("dispatching", "running"),
        ("running", "completed"),
        ("running", "failed"),
        ("running", "cancelled"),
        ("joined", "completed"),
        ("joined", "failed"),
        ("joined", "cancelled"),
    }
    if (
        not row
        or (row[0], target) not in allowed
        or (reason is None) != (target == "running")
    ):
        raise ThreadInvariant("illegal event transition")
    db.execute(
        "UPDATE main_thread_events SET state=? WHERE id=? AND state=?",
        (target, event, row[0]),
    )
    if reason:
        improvements.finalize_event_batch(db, event)
        # The stop's requester outlives its abort request, for replay and readers.
        if requested_by is None and reason in STOP_REASONS:
            requested_by = _stop_requester(db, event)
        db.execute(
            "INSERT INTO main_thread_terminals(event_id,reason,requested_by) VALUES (?,?,?)",
            (event, reason, requested_by if reason in STOP_REASONS else None),
        )
        db.execute("DELETE FROM main_thread_aborts WHERE event_id=?", (event,))
        for joined in _joined(db, event):
            # The joined texts end with their turn, the same way.
            _transition(db, joined["id"], target, reason, requested_by)


def _stop_requester(db, event):
    row = db.execute(
        """SELECT requested_by FROM main_thread_aborts WHERE event_id=?
        UNION ALL SELECT requested_by FROM main_thread_terminals WHERE event_id=?""",
        (event, event),
    ).fetchone()
    return row[0] if row else None


def _failure_reply(db, conversation, event, channel, notice, reason):
    """End the event failed with a host notice the model could not give: texted
    for an iMessage event, else on the web transcript."""
    reply = key("main-failure-notice", event)
    if channel == "imessage":
        _record_outbound(db, event, reply, notice)
    else:
        _project_message(db, conversation, message(reply, "assistant", notice))
    _transition(db, event, "failed", reason)


@dataclass(frozen=True, slots=True)
class _Texted:
    """One `message` of a turn: its transcript row marks what was texted."""

    id: str
    text: str
    media: tuple[Media, ...]


def _notice_text(event_id):
    return (
        f"your turn for text event {event_id} ended without a message() call, so "
        "the operator saw nothing on their phone. call message() now if they "
        "need an answer; otherwise do nothing."
    )


def _project_turn(db, conversation, session, turn):
    event = None
    if turn.delivery_id:
        event = db.execute(
            """SELECT e.id,e.state,e.text,e.channel,e.delivery_id,r.delivery_id AS retry
            FROM main_thread_events e LEFT JOIN main_thread_usage_retries r ON r.event_id=e.id
            WHERE e.delivery_id=? OR r.delivery_id=?""",
            (turn.delivery_id, turn.delivery_id),
        ).fetchone()
        if event and event["retry"] and turn.delivery_id != event["retry"]:
            return  # A cursor rewind must not publish the superseded attempt.
        if not event or event["state"] not in (
            "running",
            "completed",
            "failed",
            "cancelled",
        ):
            raise ThreadInvariant("unconfirmed history delivery")
        # The turn's texts, each as its own message: its head, then any joined.
        for text, delivery in (
            (event["text"], event["delivery_id"]),
            *((r["text"], r["delivery_id"]) for r in _joined(db, event["id"])),
        ):
            id = key("main-input", conversation, delivery)
            _project_message(
                db, conversation, message(id, "user", text, delivery_id=delivery)
            )
        if (limit := turn.usage_limit) and not turn.replies:
            # A limit that hits after the turn already replied falls through:
            # no retry; the replies stay on the web and the end of the turn
            # still texts the limit notice when no message reached the phone.
            _project_steps(db, conversation, session, turn)
            requester = _stop_requester(db, event["id"])
            if requester:
                # A requested stop wins over the limit: one text, not two: the
                # stop notice of a text event.
                if event["channel"] == "imessage":
                    _record_outbound(
                        db,
                        event["id"],
                        key("main-stop-notice", event["id"]),
                        STOP_NOTICES[requester],
                    )
                _transition(db, event["id"], "cancelled", "user_stop")
                return
            if limit.alternative and not event["retry"]:
                # Cursor and successor delivery identity commit together. Neither a
                # socket loss nor a lost send acknowledgement can create a third attempt.
                db.execute(
                    "INSERT INTO main_thread_usage_retries VALUES (?,?,?,?)",
                    (event["id"], str(uuid4()), limit.alternative, limit.notice),
                )
                db.execute(
                    "UPDATE main_thread_events SET state='dispatching' WHERE id=?",
                    (event["id"],),
                )
            else:
                _failure_reply(
                    db,
                    conversation,
                    event["id"],
                    event["channel"],
                    limit.notice,
                    "account_limit",
                )
            return
    texted = bool(event) and event["channel"] == "imessage"
    # A crash interrupted this text turn, or web stopped it: the sender gets
    # one fixed host notice.
    notice = None
    if texted and turn.terminal == "interrupted":
        notice = ("main-interrupt-notice", INTERRUPT_NOTICE)
    if (
        texted
        and turn.terminal == "user_stop"
        and (requester := _stop_requester(db, event["id"]))
    ):
        notice = ("main-stop-notice", STOP_NOTICES[requester])
    items = _turn_items(db, event["id"] if event else None, turn)

    def place(position):
        # The turn's messages and tapbacks after the steps before reply
        # `position`. The web shows each; a tapback of a texted event is sent.
        for before, item in items:
            if before != position:
                continue
            if isinstance(item, Reaction):
                id = key("main-reaction", item.id)
                text = f"tapback {item.type}"
                _project_message(db, conversation, message(id, "assistant", text))
                if texted and not notice:
                    _record_outbound(db, event["id"], id, text, reaction_id=item.id)
                continue
            # A texted message: an assistant row marked "sent", then its files.
            id = key("main-texted", item.id)
            _project_message(
                db, conversation, message(id, "assistant", item.text, state="sent")
            )
            for file in item.media:
                id = key("main-media", file.id)
                _project_message(
                    db,
                    conversation,
                    message(id, "assistant", f"attached {file.name}", state="sent"),
                )
                db.execute(
                    "INSERT OR IGNORE INTO message_attachment VALUES (?,?,?,?,?)",
                    (id, file.artifact_id, file.name, file.mime, file.size),
                )

    # Replies stay on the web transcript: only `message` texts the operator.
    for index, (source_id, text) in enumerate(turn.replies):
        _project_steps(db, conversation, session, turn, index)
        place(index)
        id = key("main-reply", session, source_id)
        _project_message(db, conversation, message(id, "assistant", text))
    _project_steps(db, conversation, session, turn, len(turn.replies))
    place(len(turn.replies))
    if notice:
        _record_outbound(db, event["id"], key(notice[0], event["id"]), notice[1])
    if not event:
        return  # a wake: web transcript only
    state = {
        "completed": "completed",
        "user_stop": "cancelled",
        "error": "failed",
        "disconnect": "cancelled",
        "interrupted": "failed",
    }.get(turn.terminal)
    if state is None:
        raise ThreadInvariant("unknown delivery outcome")
    requested = turn.terminal == "user_stop" and _stop_requester(db, event["id"])
    if turn.usage_limit and not requested:
        state, reason = "failed", "account_limit"
    else:
        reason = turn.terminal
    messaged = any(isinstance(item, _Texted) for _, item in items) or bool(
        db.execute(
            "SELECT 1 FROM main_thread_messages WHERE event_id=?", (event["id"],)
        ).fetchone()
    )
    if texted and not (messaged or notice or requested):
        # The account limit or a lost engine ended the turn after replies only
        # the web shows: the model could not act, so the host tells the phone.
        if turn.usage_limit:
            _failure_reply(
                db,
                conversation,
                event["id"],
                "imessage",
                turn.usage_limit.notice,
                "account_limit",
            )
            return
        if turn.terminal == "disconnect":
            _failure_reply(
                db, conversation, event["id"], "imessage", FAILURE_NOTICE, "disconnect"
            )
            return
    if reason in ("completed", "error") and improvements.has_review_batch(
        db, event["id"]
    ):
        # A review batch is a one-attempt digest, not an ordinary missing text
        # reply. Never enqueue a second turn to deliver it.
        _transition(db, event["id"], state, reason)
        return
    if texted and reason in ("completed", "error") and not messaged:
        _transition(db, event["id"], state, reason)
        _remind(db, conversation, event["id"])
        return
    if event["channel"] == "host" and not messaged and _is_notice(db, event["id"]):
        # The reminder turn sent nothing either: record it, never remind again.
        _LOG.warning("main thread reminder ended without a message")
        _project_message(
            db,
            conversation,
            message(
                key("main-silent", event["id"]),
                "notice",
                "the reminder turn ended without a message; nothing was texted",
            ),
        )
        _transition(db, event["id"], state, reason)
        return
    if not (turn.replies or items or notice or requested):
        # zeta can end a turn with no text, or as user_stop with nobody asking,
        # and a disconnected client may miss account_limit: the model could
        # not act, so the host says so (texted for a text event).
        _failure_reply(
            db,
            conversation,
            event["id"],
            event["channel"],
            FAILURE_NOTICE,
            "no_reply" if turn.terminal == "completed" else turn.terminal,
        )
        return
    _transition(db, event["id"], state, reason)


def _remind(db, conversation, event_id):
    """Queue the one host notice for a text turn that sent no message. Its
    dedupe key makes a replay or a restart queue nothing more. It is outside
    the host share (one per operator text event, which passed the operator's
    admission) and counts toward the daily event count."""
    receipt = _enqueue_host(
        db,
        NOTICE_KIND,
        {"event_id": event_id, "notice": _notice_text(event_id)},
        f"notice:{event_id}",
        host_share=False,
    )
    if receipt.state != "accepted":
        _LOG.warning("main thread reminder refused reason=%s", receipt.reason)
        _project_message(
            db,
            conversation,
            message(
                key("main-reminder-refused", event_id),
                "notice",
                f"a text turn ended without a message; no reminder ({receipt.reason})",
            ),
        )


def _is_notice(db, event_id):
    row = db.execute(
        "SELECT context FROM main_thread_events WHERE id=?", (event_id,)
    ).fetchone()
    return bool(row and row[0]) and json.loads(row[0]).get("kind") == NOTICE_KIND


def _turn_items(db, event_id, turn):
    """(replies before it, _Texted or Reaction) of each message and tapback of
    the turn, in turn order.

    A message or reply.react call whose result names the row id places it
    after the replies before that call. A row of the turn's event that no call
    names (its result was lost) follows the turn's last reply.
    """
    count = len(turn.replies)
    named = []
    for step in turn.steps:
        if not isinstance(step, Call) or step.status != "done":
            continue
        tapback = step.name in _WRITE_TOOLS and step.arguments.get("action") == REACT
        if (tapback or step.name in _MESSAGE_TOOLS) and (
            receipt := _receipt_id(step.result)
        ):
            named.append((min(step.replies_before, count), receipt))
    rows = {}
    for row in db.execute(
        f"""SELECT id,text FROM main_thread_messages WHERE event_id IS ?
        OR id IN ({",".join("?" * len(named))}) ORDER BY seq""",
        (event_id, *(receipt for _, receipt in named)),
    ):
        media = tuple(
            Media(*file)
            for file in db.execute(
                """SELECT id,artifact_id,name,mime,size FROM main_thread_message_media
                WHERE message_id=? ORDER BY seq""",
                (row["id"],),
            )
        )
        rows[row["id"]] = _Texted(row["id"], row["text"], media)
    if event_id is None:
        # A wake has no event: only rows its own calls name are its own.
        rows = {k: v for k, v in rows.items() if k in {r for _, r in named}}
    else:
        rows |= {
            row["id"]: Reaction(*row)
            for row in db.execute(
                """SELECT id,reaction FROM main_thread_reactions
                WHERE event_id=? ORDER BY seq""",
                (event_id,),
            )
        }
    placed = [(before, item) for before, r in named if (item := rows.pop(r, None))]
    return (*placed, *((count, item) for item in rows.values()))


def _receipt_id(result):
    """The row id a `message` or reply.react result names (`tools`: {ok,
    receipt: {id}}), if any."""
    try:
        value = json.loads((result or {}).get("content") or "")
        id = value["receipt"]["id"] if value.get("ok") is True else None
        return id if isinstance(id, str) else None
    except ValueError, TypeError, KeyError, AttributeError:
        return None


def step_id(session, call_id):
    return key("main-tool", session, call_id)


def tool_message(session, call_id, name, status, **fields):
    """A tool step, keyed by its zeta call so replay and live views upsert it."""
    id = step_id(session, call_id)
    tool = {"call_id": id, "name": name, "status": status, **fields}
    return message(id, "tool", "", tool=tool)


def _project_steps(db, conversation, session, turn, position=None):
    """Write the turn's steps before reply `position` (all when None), each once.

    Steps stay in the web transcript; they are never texted. A row and its
    redacted detail are written together, first write wins. A tool row's
    timing is zeta's (tool_timing_v1, in its history result).
    """
    for step in turn.steps:
        if position is not None and step.replies_before != position:
            continue
        if isinstance(step, Reasoning):
            id, role = reasoning_id(session, turn.id, step.ordinal), "reasoning"
        else:
            id, role = step_id(session, step.call_id), "tool"
        # A step's views are redacted, and the redactor can change between
        # replays: only an existing row's role and conversation must match,
        # and its views are never built again.
        row = db.execute(
            "SELECT conversation_id,role FROM messages WHERE id=?", (id,)
        ).fetchone()
        if row:
            if tuple(row) != (conversation, role):
                raise ThreadInvariant("conflicting transcript replay")
            continue
        if role == "reasoning":
            preview, fields = reasoning_view(step.text)
            value = message(id, role, preview, tool=fields)
            stored = reasoning_detail(step.text)
        else:
            fields = view(step)
            value = tool_message(
                session, step.call_id, step.name, step.status, **fields
            )
            stored = detail(step)
        _Database._put(db, conversation, value)
        db.execute("INSERT OR IGNORE INTO message_detail VALUES (?,?)", (id, stored))


def _project_message(db, conversation, value):
    """Insert a replayed row once; a replay must match the stored row."""
    row = db.execute(
        "SELECT conversation_id,role,text,delivery_id FROM messages WHERE id=?",
        (value["id"],),
    ).fetchone()
    if row:
        stored = tuple(row)
        replayed = (conversation, value["role"], value["text"], value["delivery_id"])
        if stored != replayed:
            raise ThreadInvariant("conflicting transcript replay")
        return
    _Database._put(db, conversation, value)
