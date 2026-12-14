"""Canonical inbox and outbox storage for trusted, authenticated adapters.

The migration is dormant until cutover calls MainThread.open in place of the old
writers. It archives legacy conversations in place, leaving their session IDs,
transcripts and channel tables intact. The previous writer can still open the DB
without a downgrade migration; it does not know about queued events or egress.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Literal
from uuid import uuid4

from nm_core.db import BUSY_TIMEOUT, DatabaseBusy, connect, transaction

from .conversations import _Database, insert_conversation, now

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
    delivery_id: str
    state: str


@dataclass(frozen=True, slots=True)
class Outbound:
    id: str
    event_id: str
    external_thread: str
    payload: str
    presentation: Presentation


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
)


def _open():
    # Reuse the conversation/transcript schema, without starting its SSE writer.
    _Database.initialize()
    with closing(connect("agent")) as db, transaction(db, write=True):
        for statement in _SCHEMA:
            db.execute(statement)
        row = db.execute("SELECT conversation_id FROM main_thread").fetchone()
        if row is None:
            conversation_id = uuid4().hex
            insert_conversation(db, conversation_id, "Main")
            db.execute("INSERT INTO main_thread VALUES (1,?)", (conversation_id,))
        else:
            conversation_id = row["conversation_id"]
        # Include any conversations created by an older binary after rollback.
        db.execute(
            "UPDATE conversations SET archived_at=? WHERE id<>? AND archived_at IS NULL",
            (now(), conversation_id),
        )
        return conversation_id


def _enqueue(event):
    if event.sent_at.utcoffset() is None:
        raise ValueError("Expected a timezone-aware send time.")
    route = (event.channel, event.external_thread, event.external_message_id)
    policy = event.presentation
    with closing(connect("agent")) as db, transaction(db, write=True):
        db.execute(
            """INSERT INTO main_thread_events
               (id,conversation_id,channel,external_thread,external_message_id,
                sent_at,text,authority,format,verbosity,max_chunk_chars,delivery_id)
               SELECT ?,conversation_id,?,?,?,?,?,?,?,?,?,? FROM main_thread WHERE singleton=1
               ON CONFLICT(channel,external_thread,external_message_id) DO NOTHING""",
            (
                uuid4().hex,
                *route,
                event.sent_at.astimezone(UTC).isoformat(timespec="microseconds"),
                event.text,
                event.authority,
                policy.format,
                policy.verbosity,
                policy.max_chunk_chars,
                str(uuid4()),
            ),
        )
        row = db.execute(
            """SELECT id, conversation_id, delivery_id, state FROM main_thread_events
               WHERE channel=? AND external_thread=? AND external_message_id=?""",
            route,
        ).fetchone()
        return Receipt(*row)


def _record_outbound(event_id, outbound_id, payload):
    with closing(connect("agent")) as db, transaction(db, write=True):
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
                      e.format,e.verbosity,e.max_chunk_chars
               FROM main_thread_outbound o JOIN main_thread_events e ON e.id=o.event_id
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

    async def enqueue(self, event: ChannelEvent) -> Receipt:
        """First acceptance wins; replay of the same adapter key returns its receipt.

        Adapters supply bounded text and opaque IDs. Replies use the accepted
        channel and external thread, never an address supplied by the model.
        """
        return await asyncio.to_thread(_enqueue, event)

    async def record_outbound(
        self, event_id: str, outbound_id: str, payload: str
    ) -> None:
        """Persist a reply using its stable projection ID; exact replay is a no-op."""
        await asyncio.to_thread(_record_outbound, event_id, outbound_id, payload)

    async def next_outbound(self, channel: Channel) -> Outbound | None:
        """Read the channel's oldest unacked reply without advancing the outbox.

        A channel's single consumer uses the ID for send idempotency across retries.
        """
        return await asyncio.to_thread(_next_outbound, channel)

    async def ack_outbound(self, channel: Channel, outbound_id: str) -> bool:
        """Acknowledge after external acceptance; repeated owner acks succeed."""
        return await asyncio.to_thread(_ack_outbound, channel, outbound_id)
