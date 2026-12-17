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
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Literal
from uuid import uuid4

from nm_core.db import BUSY_TIMEOUT, DatabaseBusy, connect, transaction

from .approvals import GENERALIZED
from .conversations import _Database, insert_conversation, key, message, now

EVENT_LIMIT = 200
TOKEN_LIMIT = 5_000_000

Channel = Literal["web", "imessage"]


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
    authority: Literal["interactive", "read_only"]
    presentation: Presentation


@dataclass(frozen=True, slots=True)
class Receipt:
    id: str
    conversation_id: str
    delivery_id: str | None
    state: Literal["accepted", "refused"]
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class Outbound:
    id: str
    event_id: str
    external_thread: str
    payload: str
    presentation: Presentation


@dataclass(frozen=True, slots=True)
class Delivery:
    id: str
    delivery_id: str
    text: str
    state: str
    authority: str


@dataclass(frozen=True, slots=True)
class NotificationSource:
    event_id: str | None = None
    authority: str = "read_only"
    presentation: Presentation | None = None


@dataclass(frozen=True, slots=True)
class ReplayTurn:
    id: str
    terminal: str
    delivery_id: str | None
    replies: tuple[tuple[str, str], ...]
    claims: tuple[tuple[str, str, str], ...] = ()
    wake: bool = False


class ThreadInvariant(ValueError):
    pass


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
        UNIQUE (channel, external_thread, external_message_id),
        UNIQUE (id, channel)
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
    """CREATE TABLE IF NOT EXISTS main_thread_tree_usage (
        session TEXT PRIMARY KEY, day TEXT NOT NULL, snapshot TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS main_thread_token_days (
        session TEXT NOT NULL, day TEXT NOT NULL, baseline INTEGER NOT NULL,
        PRIMARY KEY(session,day)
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
        status_id TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS main_thread_causes (
        id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES main_thread_events(id),
        session_id TEXT NOT NULL, kind TEXT NOT NULL, work_id TEXT NOT NULL,
        request TEXT NOT NULL, channel TEXT NOT NULL, external_thread TEXT NOT NULL,
        authority TEXT NOT NULL, format TEXT NOT NULL, verbosity TEXT NOT NULL,
        max_chunk_chars INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'pending', expires_at TEXT,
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
        event_id TEXT PRIMARY KEY REFERENCES main_thread_events(id), reason TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS main_thread_aborts (
        event_id TEXT PRIMARY KEY REFERENCES main_thread_events(id)
    )""",
)


def _open():
    # Reuse the conversation/transcript schema, without starting its SSE writer.
    _Database.initialize()
    with closing(connect("agent")) as db, transaction(db, write=True):
        for statement in _SCHEMA:
            db.execute(statement)
        db.execute(GENERALIZED)
        if "status_id" not in {
            column["name"]
            for column in db.execute("PRAGMA table_info(main_thread_runner)")
        }:
            db.execute("ALTER TABLE main_thread_runner ADD COLUMN status_id TEXT")
            db.execute(
                "UPDATE main_thread_runner SET status_id=? WHERE block IS NOT NULL",
                (uuid4().hex,),
            )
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


def _tree_usage(db, session):
    row = db.execute(
        "SELECT day,snapshot FROM main_thread_tree_usage WHERE session=?", (session,)
    ).fetchone()
    return (row[0], json.loads(row[1])) if row else (None, None)


def _usage_at_most(left, right):
    return all(value <= right["used"][metric] for metric, value in left["used"].items())


def _current_usage(day, snapshot, previous_day, previous, sampled_after):
    if sampled_after is not None and sampled_after[0] > day:
        raise ThreadInvariant("tree accounting disagreement")
    if previous is None:
        return snapshot
    if previous["limits"] != snapshot["limits"] or previous_day > day:
        raise ThreadInvariant("tree accounting disagreement")
    if _usage_at_most(previous, snapshot):
        return snapshot
    if previous_day != day or not _usage_at_most(snapshot, previous):
        raise ThreadInvariant("tree accounting regressed")
    # Live frames can be queued behind a newer commit. For a polled snapshot,
    # only accept that explanation if it did not regress from before the RPC.
    if sampled_after is not None:
        sampled_day, floor = sampled_after
        if sampled_day != day or (
            floor is not None and not _usage_at_most(floor, snapshot)
        ):
            raise ThreadInvariant("tree accounting regressed")
    return previous


def _observe_tree(db, snapshot, day, sampled_after):
    session = snapshot["root_session_id"]
    if session != _bound_session(db):
        raise ThreadInvariant("tree root mismatch")
    previous_day, previous = _tree_usage(db, session)
    current = _current_usage(day, snapshot, previous_day, previous, sampled_after)
    baseline = previous["used"]["tokens"] if previous_day and previous_day < day else 0
    db.execute(
        "INSERT OR IGNORE INTO main_thread_token_days VALUES (?,?,?)",
        (session, day, baseline),
    )
    baseline = db.execute(
        "SELECT baseline FROM main_thread_token_days WHERE session=? AND day=?",
        (session, day),
    ).fetchone()[0]
    if current is snapshot:
        db.execute(
            "INSERT OR REPLACE INTO main_thread_tree_usage VALUES (?,?,?)",
            (session, day, json.dumps(current)),
        )
    used = current["used"]["tokens"] - baseline
    _warn(db, "tokens", day, used, TOKEN_LIMIT)
    if current["exhausted"]:
        return "tree_budget_exhausted"
    if used >= TOKEN_LIMIT:
        return "daily_token_limit"
    return None


def _admission_refusal(db, day, snapshot, sampled_after):
    if sampled_after is not None and (
        reason := _observe_tree(db, snapshot, day, sampled_after)
    ):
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
    if event.channel not in ("web", "imessage") or event.authority not in (
        "interactive",
        "read_only",
    ):
        raise ValueError("Invalid event authority.")


def _enqueue(db, event, route, bound, snapshot, sampled_after):
    if receipt := _receipt(db, route):
        return receipt
    _validate_inbound(event)
    if _bound_session(db) != bound:
        raise ThreadInvariant("admission session changed")
    received = now()
    reason = _admission_refusal(db, received[:10], snapshot, sampled_after)
    return _write_receipt(db, event, route, received, reason)


def _write_receipt(db, event, route, received, reason):
    accepted = reason is None
    conversation = db.execute("SELECT conversation_id FROM main_thread").fetchone()[0]
    identity = uuid4().hex
    delivery = str(uuid4()) if accepted else None
    if accepted:
        policy = event.presentation
        db.execute(
            """INSERT INTO main_thread_events
               (id,conversation_id,channel,external_thread,external_message_id,
                sent_at,text,authority,format,verbosity,max_chunk_chars,delivery_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                identity,
                conversation,
                *route,
                event.sent_at.astimezone(UTC).isoformat(timespec="microseconds"),
                event.text,
                effective_authority(event.channel, event.authority),
                policy.format,
                policy.verbosity,
                policy.max_chunk_chars,
                delivery,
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


def effective_authority(channel, *bounds):
    return (
        "interactive"
        if channel == "web"
        and bounds
        and all(bound == "interactive" for bound in bounds)
        else "read_only"
    )


def _record_outbound(db, event_id, outbound_id, payload):
    if row := db.execute(
        "SELECT event_id,payload FROM main_thread_outbound WHERE id=?",
        (outbound_id,),
    ).fetchone():
        if tuple(row) != (event_id, payload):
            raise ValueError("Outbound ID already belongs to a different reply.")
        return
    inserted = db.execute(
        """INSERT INTO main_thread_outbound(id,event_id,channel,payload)
           SELECT ?,id,channel,? FROM main_thread_events WHERE id=?""",
        (outbound_id, payload, event_id),
    )
    if not inserted.rowcount:
        raise ValueError("Unknown source event.")


def _next_outbound(channel):
    with closing(connect("agent")) as db, transaction(db):
        row = db.execute(
            """SELECT o.id,o.event_id,e.external_thread,o.payload,
                      coalesce(w.format,e.format) AS format,
                      coalesce(w.verbosity,e.verbosity) AS verbosity,
                      coalesce(w.max_chunk_chars,e.max_chunk_chars) AS max_chunk_chars
               FROM main_thread_outbound o JOIN main_thread_events e ON e.id=o.event_id
               LEFT JOIN main_thread_reply_wakes rw ON rw.reply_id=o.id
               LEFT JOIN main_thread_wakes w ON w.id=rw.wake_id
               WHERE o.channel=? AND o.acknowledged_at IS NULL ORDER BY o.seq LIMIT 1""",
            (channel,),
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
        )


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
        snapshot, sampled_after = await self._admission_sample(bound, observe)
        return await self._db(
            lambda db: _enqueue(db, event, route, bound, snapshot, sampled_after),
            write=True,
        )

    async def _admission_sample(self, bound, observe):
        if not bound:
            return None, None
        if observe is None:
            raise ThreadInvariant("bound admission requires current tree status")
        floor = await self._tree_sample_floor(bound)
        return await observe(bound), floor

    async def _tree_sample_floor(self, session):
        return await self._db(lambda db: (now()[:10], _tree_usage(db, session)[1]))

    async def observe_tree(self, snapshot, *, sampled_after=None):
        return await self._db(
            lambda db: _observe_tree(db, snapshot, now()[:10], sampled_after),
            write=True,
        )

    async def warnings(self):
        return await self._db(
            lambda db: [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM main_thread_warnings WHERE day=? ORDER BY rowid",
                    (now()[:10],),
                )
            ]
        )

    async def next_outbound(self, channel: Channel) -> Outbound | None:
        """Read the channel's oldest unacked reply without advancing the outbox.

        A channel's single consumer uses the ID for send idempotency across retries.
        """
        return await asyncio.to_thread(_next_outbound, channel)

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

    async def checkpoint(self):
        def read(db):
            return dict(
                db.execute("""SELECT r.*,c.zeta_session AS session_id
                FROM main_thread_runner r JOIN main_thread m USING(singleton)
                JOIN conversations c ON c.id=m.conversation_id""").fetchone()
            )

        return await self._db(read)

    async def phase(self, phase):
        await self._db(
            lambda db: db.execute("UPDATE main_thread_runner SET phase=?", (phase,)),
            write=True,
        )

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
                dict(row)
                for row in db.execute(
                    """SELECT rowid AS seq,id,role,text,created_at,delivery_id
                    FROM messages WHERE conversation_id=? AND rowid>?
                    ORDER BY rowid LIMIT 128""",
                    (self.conversation_id, after),
                )
            ]
            status = db.execute("""SELECT status_id AS id,block,blocked_at,blocked_event
                FROM main_thread_runner WHERE status_id IS NOT NULL""").fetchone()
            return messages, dict(status) if status else None

        return await self._db(read)

    async def active(self):
        return await self._db(_active)

    async def claim_next(self):
        def write(db):
            if active := _active(db):
                return active
            row = db.execute("""UPDATE main_thread_events SET state='dispatching'
                WHERE seq=(SELECT seq FROM main_thread_events WHERE state='queued'
                           ORDER BY sent_at,seq LIMIT 1) AND state='queued'
                RETURNING id,delivery_id,text,state, CASE WHEN channel='web' THEN authority ELSE 'read_only' END""").fetchone()
            return Delivery(*row) if row else None

        return await self._db(write, write=True)

    async def cancel(self, event_id):
        """Cancel queued input or durably request an explicit abort of running input."""

        def write(db):
            row = db.execute(
                "SELECT state FROM main_thread_events WHERE id=?", (event_id,)
            ).fetchone()
            if row is None or row[0] not in ("queued", "dispatching", "running"):
                return False
            if row[0] == "queued":
                _transition(db, event_id, "cancelled", "cancelled_before_send")
            else:
                db.execute(
                    "INSERT OR IGNORE INTO main_thread_aborts VALUES (?)", (event_id,)
                )
            return True

        return await self._db(write, write=True)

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
                SELECT ?,id,?,?,?,?,channel,external_thread,'read_only',format,verbosity,max_chunk_chars
                FROM main_thread_events WHERE id=?""",
                (cause, session, kind, work_id, encoded, event_id),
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

    async def cause_result(self, cause, state, expires_at=None):
        def write(db):
            if not db.execute(
                """UPDATE main_thread_causes SET state=?,expires_at=? WHERE id=?
                    AND (state='pending' OR (state=? AND expires_at IS ?))""",
                (state, expires_at, cause, state, expires_at),
            ).rowcount:
                raise ThreadInvariant("conflicting cause result")

        await self._db(write, write=True)

    async def project(self, session, cursor, turns, next_cursor):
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

        await self._db(write, write=True)


def _active(db):
    row = db.execute("""SELECT id,delivery_id,text,state, CASE WHEN channel='web' THEN authority ELSE 'read_only' END FROM main_thread_events
        WHERE state IN ('dispatching','running')""").fetchone()
    return Delivery(*row) if row else None


def _transition(db, event, target, reason):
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
        db.execute("INSERT INTO main_thread_terminals VALUES (?,?)", (event, reason))
        db.execute("DELETE FROM main_thread_aborts WHERE event_id=?", (event,))


def _notification_source(db, session, claims):
    sources = []
    for cause, kind, work in claims:
        row = db.execute(
            """SELECT * FROM main_thread_causes WHERE id=? AND session_id=?
            AND kind=? AND work_id=? AND state='accepted'""",
            (cause, session, kind, work),
        ).fetchone()
        if not row:
            return NotificationSource()
        sources.append(row)
    if not sources:
        return NotificationSource()
    if len({(r["channel"], r["external_thread"]) for r in sources}) != 1:
        return NotificationSource()
    # Deferred work does not inherit the root's MCP write binding (Z4).
    authority = "read_only"
    return NotificationSource(
        min(r["event_id"] for r in sources),
        authority,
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


def _project_turn(db, conversation, session, turn):
    event = None
    if turn.delivery_id:
        event = db.execute(
            "SELECT id,state,text FROM main_thread_events WHERE delivery_id=?",
            (turn.delivery_id,),
        ).fetchone()
        if not event or event["state"] not in (
            "running",
            "completed",
            "failed",
            "cancelled",
        ):
            raise ThreadInvariant("unconfirmed history delivery")
        id = key("main-input", conversation, turn.delivery_id)
        _project_message(
            db,
            conversation,
            message(id, "user", event["text"], delivery_id=turn.delivery_id),
        )
    wake = None
    owner = event["id"] if event else None
    if turn.wake or not event:
        wake = key("main-wake", session, turn.id)
        source = _notification_source(db, session, turn.claims)
        policy = source.presentation
        values = (
            wake,
            session,
            source.event_id,
            source.authority,
            policy.format if policy else None,
            policy.verbosity if policy else None,
            policy.max_chunk_chars if policy else None,
        )
        db.execute(
            "INSERT OR IGNORE INTO main_thread_wakes VALUES (?,?,?,?,?,?,?)", values
        )
        if (
            tuple(
                db.execute(
                    "SELECT * FROM main_thread_wakes WHERE id=?", (wake,)
                ).fetchone()
            )
            != values
        ):
            raise ThreadInvariant("conflicting wake replay")
        owner = source.event_id
    for source_id, text in turn.replies:
        id = key("main-reply", session, source_id)
        _project_message(db, conversation, message(id, "assistant", text))
        if wake:
            db.execute(
                "INSERT OR IGNORE INTO main_thread_reply_wakes VALUES (?,?)", (id, wake)
            )
        if owner:
            _record_outbound(db, owner, id, text)
    if event:
        state = {
            "completed": "completed",
            "user_stop": "cancelled",
            "error": "failed",
            "disconnect": "cancelled",
        }.get(turn.terminal)
        if state is None:
            raise ThreadInvariant("unknown delivery outcome")
        _transition(db, event["id"], state, turn.terminal)


def _project_message(db, conversation, value):
    row = db.execute(
        "SELECT conversation_id,role,text,delivery_id FROM messages WHERE id=?",
        (value["id"],),
    ).fetchone()
    if row:
        if tuple(row) != (
            conversation,
            value["role"],
            value["text"],
            value["delivery_id"],
        ):
            raise ThreadInvariant("conflicting transcript replay")
        return
    _Database._put(db, conversation, value)
