"""Canonical inbox and outbox storage for trusted, authenticated adapters.

The migration is dormant until cutover calls MainThread.open in place of the old
writers. It archives legacy conversations in place, leaving their session IDs,
transcripts and channel tables intact. The previous writer can still open the DB
without a downgrade migration; it does not know about queued events or egress.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Literal
from uuid import uuid4

from nm_core.agent import EVENT_LIMIT, TOKEN_LIMIT
from nm_core.db import BUSY_TIMEOUT, DatabaseBusy, connect, transaction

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
from .media import ATTACH
from .steps import (
    Call,
    Reasoning,
    detail,
    reasoning_detail,
    reasoning_id,
    reasoning_view,
    timing,
    view,
)
from .tapback import EVENT_PREFIX, REACT

INTERRUPT_NOTICE = "interrupted; please send it again"
STOP_NOTICE = "stopped from web"
FAILURE_NOTICE = "could not complete this request; please try again"
# Terminal reasons of a stop: a cancel before send or an explicit abort.
STOP_REASONS = ("cancelled_before_send", "user_stop")

Channel = Literal["web", "imessage"]
# D3: a texted turn texts its first interim reply; a later one only this long
# after the last interim text of the turn. Every reply stays on web.
INTERIM_GAP = timedelta(minutes=10)
# The MCP write tool, bare and as zeta names it under the "nm" server.
_WRITE_TOOLS = frozenset({"nm_write", "nm__nm_write"})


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
    """One reply.attach of an event: an artifact sent as a file, never a path."""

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
    id: str
    event_id: str
    external_thread: str
    payload: str  # a media or reaction row's payload is its transcript text
    presentation: Presentation
    media: Media | None = None
    reaction: str | None = None  # a tapback type, sent to `reply_to`
    reply_to: str | None = (
        None  # the event's external message id, when threaded or a tapback
    )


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


# Every delivery has the same authority. The NOT NULL `authority` columns of
# events, causes, and wakes are legacy: new rows write LEGACY_AUTHORITY, and
# nothing reads them.
LEGACY_AUTHORITY = "interactive"
_DELIVERY = """id,delivery_id,text,state,channel,sent_at,format,verbosity,max_chunk_chars,context"""


@dataclass(frozen=True, slots=True)
class NotificationSource:
    event_id: str | None = None
    presentation: Presentation | None = None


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
    associations: tuple[tuple[str, str, str, str], ...] = ()
    # Top-level tool calls and nonblank thinking parts, in history order.
    steps: tuple[Call | Reasoning, ...] = ()
    usage_limit: UsageLimit | None = None


@dataclass(frozen=True, slots=True)
class Interim:
    """A running texted turn: when its next interim reply can be decided (D3).

    `first`: no interim reply is decided yet, so the next one is texted.
    `due`: else the earliest call start that can open INTERIM_GAP, or None
    when the call of the last texted interim reply has no timing yet.
    """

    first: bool
    due: datetime | None


class ThreadInvariant(ValueError):
    pass


class ReplyRefused(Exception):
    """reply.thread or reply.react has no text to land on (`_reply_target`)."""

    def __init__(self, code: Literal["no_active_event", "not_texted", "no_message"]):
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
        channel TEXT NOT NULL CHECK (channel IN ('web','imessage')),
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
    """CREATE TABLE IF NOT EXISTS main_thread_warnings (
        id TEXT PRIMARY KEY, metric TEXT NOT NULL, day TEXT NOT NULL, percent INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS main_thread_outbound (
        seq INTEGER PRIMARY KEY,
        id TEXT NOT NULL UNIQUE,
        event_id TEXT NOT NULL,
        channel TEXT NOT NULL,
        payload TEXT NOT NULL,
        acknowledged_at TEXT,
        FOREIGN KEY (event_id, channel) REFERENCES main_thread_events(id, channel)
    )""",
    # reply.attach rows, bound to the event that was active; its turn projection
    # places each in the transcript and, for a texted event, in the outbox.
    """CREATE TABLE IF NOT EXISTS main_thread_media (
        seq INTEGER PRIMARY KEY,
        id TEXT NOT NULL UNIQUE,
        event_id TEXT NOT NULL REFERENCES main_thread_events(id),
        artifact_id TEXT NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL,
        size INTEGER NOT NULL
    )""",
    # reply.thread marks: every outbound row of a marked event is sent as a
    # reply to the event's own external message.
    """CREATE TABLE IF NOT EXISTS main_thread_threaded (
        event_id TEXT PRIMARY KEY REFERENCES main_thread_events(id)
    )""",
    # reply.react rows, bound like main_thread_media.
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
    """CREATE TABLE IF NOT EXISTS main_thread_causes (
        id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES main_thread_events(id),
        session_id TEXT NOT NULL, kind TEXT NOT NULL, work_id TEXT NOT NULL,
        request TEXT NOT NULL, channel TEXT NOT NULL, external_thread TEXT NOT NULL,
        authority TEXT NOT NULL, format TEXT NOT NULL, verbosity TEXT NOT NULL,
        max_chunk_chars INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'pending', expires_at TEXT,
        expected_source TEXT, owned_source TEXT, owned_wake TEXT,
        UNIQUE(session_id,kind,work_id)
    )""",
    """CREATE TABLE IF NOT EXISTS main_thread_wakes (
        id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
        event_id TEXT REFERENCES main_thread_events(id), authority TEXT NOT NULL,
        format TEXT, verbosity TEXT, max_chunk_chars INTEGER
    )""",
    """CREATE TABLE IF NOT EXISTS main_thread_reply_wakes (
        reply_id TEXT PRIMARY KEY REFERENCES messages(id), wake_id TEXT NOT NULL
            REFERENCES main_thread_wakes(id)
    )""",
    """CREATE TABLE IF NOT EXISTS main_thread_terminals (
        event_id TEXT PRIMARY KEY REFERENCES main_thread_events(id), reason TEXT NOT NULL,
        requested_by TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS main_thread_aborts (
        event_id TEXT PRIMARY KEY REFERENCES main_thread_events(id), requested_by TEXT
    )""",
    # A text joined to a held head's turn at its claim (state 'joined'): it ends
    # with the head, with the same terminal.
    """CREATE TABLE IF NOT EXISTS main_thread_joins (
        event_id TEXT PRIMARY KEY REFERENCES main_thread_events(id),
        head_id TEXT NOT NULL REFERENCES main_thread_events(id)
    )""",
)


def _open():
    # Reuse the conversation/transcript schema, without starting its SSE writer.
    _Database.initialize()
    with closing(connect("agent")) as db, transaction(db, write=True):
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
            ("main_thread_causes", ("expected_source", "owned_source", "owned_wake")),
            ("main_thread_terminals", ("requested_by",)),
            ("main_thread_aborts", ("requested_by",)),
            ("main_thread_outbound", ("media_id", "reaction_id")),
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


def _validate_inbound(event):
    if event.sent_at.utcoffset() is None:
        raise ValueError("Expected a timezone-aware send time.")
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
    """
    data = {
        "kind": "channel_event",
        "schema": 1,
        "channel": delivery.channel,
        "event_id": delivery.id,
        "sent_at": delivery.sent_at,
        "reply": {
            "channel": delivery.channel,
            "format": delivery.format,
            "verbosity": delivery.verbosity,
            "max_chunk_chars": delivery.max_chunk_chars,
        },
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


def _record_outbound(
    db, event_id, outbound_id, payload, media_id=None, reaction_id=None
):
    if row := db.execute(
        """SELECT event_id,payload,media_id,reaction_id FROM main_thread_outbound
        WHERE id=?""",
        (outbound_id,),
    ).fetchone():
        if tuple(row) != (event_id, payload, media_id, reaction_id):
            raise ValueError("Outbound ID already belongs to a different reply.")
        return
    inserted = db.execute(
        """INSERT INTO main_thread_outbound(id,event_id,channel,payload,media_id,
           reaction_id) SELECT ?,id,channel,?,?,? FROM main_thread_events WHERE id=?""",
        (outbound_id, payload, media_id, reaction_id, event_id),
    )
    if not inserted.rowcount:
        raise ValueError("Unknown source event.")


def _reply_target(db, event_id) -> str:
    """The Linq message id a reply to `event_id` lands on, read in the caller's
    write transaction so the "still active" check and its insert are one step.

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
    if row[0] != "imessage":
        raise ReplyRefused("not_texted")
    if not row[1] or row[1].startswith(EVENT_PREFIX):
        raise ReplyRefused("no_message")
    return row[1]


def _outbound(where, params):
    """One outbound row with the presentation it was texted with, or None."""
    with closing(connect("agent")) as db, transaction(db):
        row = db.execute(
            f"""SELECT o.id,o.event_id,e.external_thread,o.payload,
                      coalesce(w.format,e.format) AS format,
                      coalesce(w.verbosity,e.verbosity) AS verbosity,
                      coalesce(w.max_chunk_chars,e.max_chunk_chars) AS max_chunk_chars,
                      m.id AS media,m.artifact_id,m.name,m.mime,m.size,
                      r.reaction,
                      CASE WHEN r.id IS NOT NULL OR t.event_id IS NOT NULL
                      THEN e.external_message_id END AS reply_to
               FROM main_thread_outbound o JOIN main_thread_events e ON e.id=o.event_id
               LEFT JOIN main_thread_media m ON m.id=o.media_id
               LEFT JOIN main_thread_reactions r ON r.id=o.reaction_id
               LEFT JOIN main_thread_threaded t ON t.event_id=o.event_id
               LEFT JOIN main_thread_reply_wakes rw ON rw.reply_id=o.id
               LEFT JOIN main_thread_wakes w ON w.id=rw.wake_id
               WHERE {where} ORDER BY o.seq LIMIT 1""",
            params,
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


def _next_outbound(channel):
    return _outbound("o.channel=? AND o.acknowledged_at IS NULL", (channel,))


def _ack_outbound(channel, outbound_id):
    with closing(connect("agent")) as db, transaction(db, write=True):
        return bool(
            db.execute(
                """UPDATE main_thread_outbound SET acknowledged_at=coalesce(acknowledged_at,?)
               WHERE channel=? AND id=?""",
                (now(), channel, outbound_id),
            ).rowcount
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
        """Read the channel's oldest unacked reply without advancing the outbox.

        A channel's single consumer uses the ID for send idempotency across retries.
        """
        return await asyncio.to_thread(_next_outbound, channel)

    async def outbound(self, channel: Channel, outbound_id: str) -> Outbound | None:
        """Read one of the channel's replies, acknowledged or not (a resend)."""
        return await asyncio.to_thread(
            _outbound, "o.channel=? AND o.id=?", (channel, outbound_id)
        )

    async def ack_outbound(self, channel: Channel, outbound_id: str) -> bool:
        """Acknowledge after external acceptance; repeated owner acks succeed."""
        return await asyncio.to_thread(_ack_outbound, channel, outbound_id)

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
        Refuses, changing nothing, while an event is active or a cause of this
        root can still route a reply; queued events go to the new root.
        """

        def write(db):
            if _bound_session(db) != session or _active(db) is not None:
                return False
            at = datetime.now(UTC)
            for state, expires, owned in db.execute(
                """SELECT state,expires_at,owned_source FROM main_thread_causes
                WHERE session_id=? AND state IN ('pending','accepted')""",
                (session,),
            ):
                if state == "pending" or (
                    owned is None
                    and (expires is None or datetime.fromisoformat(expires) > at)
                ):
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
                    m.delivery_id,m.tool,a.artifact_id,a.name,a.mime,a.size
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

    async def add_media(self, event_id, fields) -> Media | None:
        """Bind one attach to `event_id` while it is still active, else None."""
        media = Media(uuid4().hex, **fields)

        def write(db):
            inserted = db.execute(
                """INSERT INTO main_thread_media(id,event_id,artifact_id,name,mime,size)
                SELECT ?,id,?,?,?,? FROM main_thread_events
                WHERE id=? AND state IN ('dispatching','running')""",
                (
                    media.id,
                    media.artifact_id,
                    media.name,
                    media.mime,
                    media.size,
                    event_id,
                ),
            )
            return media if inserted.rowcount else None

        return await self._db(write, write=True)

    async def thread_replies(self, event_id) -> None:
        """Mark `event_id` so its replies are sent as a reply to its own
        message; repeating it succeeds. Raises ReplyRefused like add_reaction."""

        def write(db):
            _reply_target(db, event_id)
            db.execute(
                "INSERT OR IGNORE INTO main_thread_threaded(event_id) VALUES(?)",
                (event_id,),
            )

        return await self._db(write, write=True)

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

    async def claim_next(self, *, join=None):
        """Claim the head of the queue. When the head is `join` (a held text),
        the texts of its chat queued right behind it join its turn: one
        delivery, recorded here, so a restart resumes the same set."""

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
            if row[0] == join:
                for event in _join_run(db, join):
                    db.execute(
                        "UPDATE main_thread_events SET state='joined' WHERE id=?",
                        (event,),
                    )
                    db.execute(
                        "INSERT INTO main_thread_joins VALUES (?,?)", (event, join)
                    )
            return _active(db)

        return await self._db(write, write=True)

    async def join_run(self, head):
        """The events that claim_next(join=head) would join now."""
        return await self._db(lambda db: _join_run(db, head))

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

    async def stage_cause(self, event_id, session, kind, work_id, context_json, ttl):
        def write(db):
            bound = db.execute(
                "SELECT zeta_session FROM conversations WHERE id=?",
                (self.conversation_id,),
            ).fetchone()[0]
            if bound != session:
                raise ThreadInvariant("cause session mismatch")
            row = db.execute(
                """SELECT id,request,event_id FROM main_thread_causes
                WHERE session_id=? AND kind=? AND work_id=?""",
                (session, kind, work_id),
            ).fetchone()
            cause = row[0] if row else uuid4().hex
            request = {
                "session_id": session,
                "work": {"kind": kind, "id": work_id},
                "correlation_key": cause,
                "context": json.loads(context_json),
            }
            if ttl is not None:
                request["ttl_seconds"] = ttl
            encoded = json.dumps(
                request, sort_keys=True, ensure_ascii=False, separators=(",", ":")
            )
            if row:
                if (encoded, event_id) != tuple(row)[1:]:
                    raise ThreadInvariant("changed cause registration")
            elif not db.execute(
                """INSERT INTO main_thread_causes
                (id,event_id,session_id,kind,work_id,request,channel,external_thread,
                 authority,format,verbosity,max_chunk_chars)
                SELECT ?,id,?,?,?,?,channel,external_thread,?,format,verbosity,max_chunk_chars
                FROM main_thread_events WHERE id=?""",
                (cause, session, kind, work_id, encoded, LEGACY_AUTHORITY, event_id),
            ).rowcount:
                raise ThreadInvariant("unknown source event")
            return request

        return await self._db(write, write=True)

    async def pending_causes(self, session):
        return await self._db(
            lambda db: [
                json.loads(r[0])
                for r in db.execute(
                    "SELECT request FROM main_thread_causes WHERE session_id=? AND state='pending' ORDER BY rowid",
                    (session,),
                )
            ]
        )

    async def cause_result(self, cause, state, expires_at=None, source=None):
        def write(db):
            if not db.execute(
                """UPDATE main_thread_causes SET state=?,expires_at=?,expected_source=? WHERE id=?
                    AND (state='pending' OR (state=? AND expires_at IS ? AND expected_source IS ?))""",
                (state, expires_at, source, cause, state, expires_at, source),
            ).rowcount:
                raise ThreadInvariant("conflicting cause result")

        await self._db(write, write=True)

    async def project(self, session, cursor, turns, next_cursor, running=None):
        """Commit replayed turns, and text the running turn's decided interim
        replies (`running`: its open tail as a ReplayTurn, terminal "running").

        Returns the running turn's Interim, or None when no texted turn runs.
        """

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
            return running and _project_running(db, session, running)

        return await self._db(write, write=True)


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


def _wake_sources(db, session, wake, associations):
    """The accepted causes this wake can own, or () when it owns none. Reads only."""
    sources = []
    for notification, cause, kind, work in associations:
        row = db.execute(
            """SELECT * FROM main_thread_causes WHERE id=? AND session_id=?
            AND kind=? AND work_id=? AND state='accepted'
            AND (expected_source IS NULL OR expected_source=?)
            AND (owned_source IS NULL OR (owned_source=? AND owned_wake=?))
            AND NOT EXISTS (SELECT 1 FROM main_thread_causes other
                WHERE other.session_id=? AND other.id<>? AND
                (other.owned_source=? OR other.expected_source=?))""",
            (
                cause,
                session,
                kind,
                work,
                notification,
                notification,
                wake,
                session,
                cause,
                notification,
                notification,
            ),
        ).fetchone()
        if not row:
            return ()
        sources.append(row)
    if len({(r["channel"], r["external_thread"]) for r in sources}) != 1:
        return ()
    if len({r["id"] for r in sources}) != len(sources):
        return ()
    return tuple(sources)


def _notification_source(db, session, wake, associations):
    sources = _wake_sources(db, session, wake, associations)
    if not sources:
        return NotificationSource()
    for notification, cause, _, _ in associations:
        db.execute(
            "UPDATE main_thread_causes SET owned_source=?,owned_wake=? WHERE id=?",
            (notification, wake, cause),
        )
    return NotificationSource(
        min(r["event_id"] for r in sources),
        Presentation(
            format="plain_text"
            if any(r["format"] == "plain_text" for r in sources)
            else "markdown",
            verbosity="short"
            if any(r["verbosity"] == "short" for r in sources)
            else "normal",
            max_chunk_chars=min(
                (r["max_chunk_chars"] for r in sources if r["max_chunk_chars"]),
                default=0,
            ),
        ),
    )


def _failure_reply(db, conversation, event, channel, notice, reason):
    reply = key("main-failure-notice", event)
    if channel == "web":
        _project_message(db, conversation, message(reply, "assistant", notice))
    else:
        _record_outbound(db, event, reply, notice)
    _transition(db, event, "failed", reason)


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
            # that text is the event's one reply, with no retry and no notice.
            _project_steps(db, conversation, session, turn)
            requester = _stop_requester(db, event["id"])
            if requester:
                # A requested stop wins over the limit: one text, not two. An
                # iMessage stop was confirmed when it was asked; a web stop of a
                # text event sends the usual stop notice.
                if requester == "web" and event["channel"] != "web":
                    _record_outbound(
                        db,
                        event["id"],
                        key("main-stop-notice", event["id"]),
                        STOP_NOTICE,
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
    wake = None
    owner = event["id"] if event else None
    if not event:
        wake = key("main-wake", session, turn.id)
        existing = db.execute(
            "SELECT event_id FROM main_thread_wakes WHERE id=?", (wake,)
        ).fetchone()
        if existing and existing[0] is not None:
            return  # A later branch cannot transfer committed ownership.
        source = _notification_source(db, session, wake, turn.associations)
        policy = source.presentation
        values = (
            wake,
            session,
            source.event_id,
            LEGACY_AUTHORITY,
            policy.format if policy else None,
            policy.verbosity if policy else None,
            policy.max_chunk_chars if policy else None,
        )
        if existing is None:
            db.execute("INSERT INTO main_thread_wakes VALUES (?,?,?,?,?,?,?)", values)
        elif existing[0] is None and source.event_id is not None:
            db.execute(
                "UPDATE main_thread_wakes SET event_id=?,authority=?,format=?,verbosity=?,max_chunk_chars=? WHERE id=?",
                (*values[2:], wake),
            )
        owner = source.event_id
    # The web transcript is the web delivery: web owners get no outbound rows.
    channel = owner and (
        event["channel"]
        if event
        else db.execute(
            "SELECT channel FROM main_thread_events WHERE id=?", (owner,)
        ).fetchone()[0]
    )
    texted = channel not in (None, "web")
    # A crash interrupted this text turn, or web stopped it: its partial
    # replies stay web-only, and the sender gets one fixed notice instead.
    notice = None
    if texted and event and turn.terminal == "interrupted":
        notice = ("main-interrupt-notice", INTERRUPT_NOTICE)
    if (
        texted
        and event
        and turn.terminal == "user_stop"
        and _stop_requester(db, event["id"]) == "web"
    ):
        notice = ("main-stop-notice", STOP_NOTICE)
    sent = _texted_replies(turn)[0] if texted else ()
    media = _turn_media(db, event["id"], turn) if event else ()

    def attach(position):
        # The event's files and tapbacks after the steps before reply
        # `position`: the web shows each; a texted event sends it after the
        # replies before it.
        for before, item in media:
            if before != position:
                continue
            if isinstance(item, Reaction):
                id = key("main-reaction", item.id)
                text = f"tapback {item.type}"
                _project_message(db, conversation, message(id, "assistant", text))
                if texted and not notice:
                    _record_outbound(db, owner, id, text, reaction_id=item.id)
                continue
            id = key("main-media", item.id)
            text = f"attached {item.name}"
            _project_message(db, conversation, message(id, "assistant", text))
            db.execute(
                "INSERT OR IGNORE INTO message_attachment VALUES (?,?,?,?,?)",
                (id, item.artifact_id, item.name, item.mime, item.size),
            )
            if texted and not notice:
                _record_outbound(db, owner, id, text, item.id)

    for index, (source_id, text) in enumerate(turn.replies):
        _project_steps(db, conversation, session, turn, index)
        attach(index)
        id = key("main-reply", session, source_id)
        _project_message(db, conversation, message(id, "assistant", text))
        if wake:
            db.execute(
                "INSERT OR IGNORE INTO main_thread_reply_wakes VALUES (?,?)", (id, wake)
            )
        if texted and not notice and index in sent:
            _record_outbound(db, owner, id, text)
    _project_steps(db, conversation, session, turn, len(turn.replies))
    attach(len(turn.replies))
    if notice:
        _record_outbound(db, owner, key(notice[0], event["id"]), notice[1])
    if event:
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
        if not (turn.replies or media or notice or requested):
            # Every accepted event ends with one reply or notice on its channel:
            # zeta can end a turn with no text, or as user_stop with nobody
            # asking. A disconnected client may also miss account_limit.
            _failure_reply(
                db,
                conversation,
                event["id"],
                channel,
                FAILURE_NOTICE,
                "no_reply" if turn.terminal == "completed" else turn.terminal,
            )
            return
        _transition(db, event["id"], state, reason)


def _turn_media(db, event_id, turn):
    """(replies before it, Media or Reaction) of each attach and tapback of the
    event, in turn order.

    A reply.attach or reply.react call whose result names the row id places it
    after the replies before that call. A row no call names (its result was
    lost) follows the turn's last reply.
    """
    rows = {
        row["id"]: Media(*row)
        for row in db.execute(
            """SELECT id,artifact_id,name,mime,size FROM main_thread_media
            WHERE event_id=? ORDER BY seq""",
            (event_id,),
        )
    } | {
        row["id"]: Reaction(*row)
        for row in db.execute(
            """SELECT id,reaction FROM main_thread_reactions
            WHERE event_id=? ORDER BY seq""",
            (event_id,),
        )
    }
    count, placed = len(turn.replies), []
    for step in turn.steps:
        if (
            isinstance(step, Call)
            and step.name in _WRITE_TOOLS
            and step.arguments.get("action") in (ATTACH, REACT)
            and (item := rows.pop(_attach_receipt(step.result), None))
        ):
            placed.append((min(step.replies_before, count), item))
    return (*placed, *((count, item) for item in rows.values()))


def _attach_receipt(result):
    """The row id a reply.attach or reply.react result names (`tools`: {ok,
    receipt}), if any."""
    try:
        value = json.loads((result or {}).get("content") or "")
        id = value["receipt"]["id"] if value.get("ok") is True else None
        return id if isinstance(id, str) else None
    except ValueError, TypeError, KeyError, AttributeError:
        return None


def _texted_replies(turn, *, running=False):
    """The indexes of a texted turn's replies that go to its chat (D3).

    An interim reply is one a tool call follows in the turn; the final reply
    is the last. The final reply, and a reply no call follows, is always
    texted; the first interim reply too. A later interim reply is texted only
    when its next call started at least INTERIM_GAP after the call that
    followed the last texted interim reply. Only durable history decides
    (zeta's tool_timing_v1 `started_at`), so a replay or a restart projects
    the same rows; a call without timing never opens the gap.

    While the turn runs, only final decisions count: the open tail (a reply
    no call follows yet) is undecided. Every other call has a durable result
    (a later reply needs the next assistant message, which zeta writes after
    every result), and a result's timing never changes, except for the
    running last call, after which no reply follows yet. History only grows,
    so each index decided while running is in the ended turn's set.
    Returns (indexes, Interim of what the running turn can decide next).
    """
    following = _following_calls(turn)
    # While running, only replies a call follows can be decided: none is final.
    count = len(following) if running else len(turn.replies)
    final = None if running else count - 1
    sent, first, last = set(), True, None
    for index in range(count):
        call = following.get(index)
        if call is None or index == final:
            sent.add(index)
            continue
        started = timing(call)["started_at"]
        at = datetime.fromisoformat(started) if started else None
        if first or (at and last and at - last >= INTERIM_GAP):
            sent.add(index)
            last = at
        first = False
    return sent, Interim(first, last and last + INTERIM_GAP)


def _project_running(db, session, turn):
    """Text the decided interim replies of a running texted turn now (D3).

    The same outbound ids and payloads as _project_turn writes at the end, so
    the end, a replay, or a restart finds each row and adds none; the web
    transcript waits for the end. A reply texted here stays texted even when
    the turn later ends with a notice. Returns the turn's Interim, or None
    when the open tail is no running texted turn.
    """
    if turn.delivery_id:
        event = db.execute(
            """SELECT e.id,e.state,e.channel,r.delivery_id AS retry
            FROM main_thread_events e LEFT JOIN main_thread_usage_retries r ON r.event_id=e.id
            WHERE e.delivery_id=? OR r.delivery_id=?""",
            (turn.delivery_id, turn.delivery_id),
        ).fetchone()
        if (
            not event
            or event["state"] != "running"
            or (event["retry"] and turn.delivery_id != event["retry"])
            or db.execute(
                "SELECT 1 FROM main_thread_aborts WHERE event_id=?", (event["id"],)
            ).fetchone()
        ):
            return None  # a stop's partial replies stay web-only
        owner, channel = event["id"], event["channel"]
    else:
        wake = key("main-wake", session, turn.id)
        sources = _wake_sources(db, session, wake, turn.associations)
        if not sources:
            return None
        owner, channel = min(r["event_id"] for r in sources), sources[0]["channel"]
    if channel == "web":
        return None
    sent, interim = _texted_replies(turn, running=True)
    for index in sorted(sent):
        source_id, text = turn.replies[index]
        _record_outbound(db, owner, key("main-reply", session, source_id), text)
    return interim


def _following_calls(turn):
    """Reply index -> the first tool call that follows that reply in the turn."""
    count, following = len(turn.replies), {}
    for step in turn.steps:
        if isinstance(step, Call):
            for index in range(len(following), min(step.replies_before, count)):
                following[index] = step
    return following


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
