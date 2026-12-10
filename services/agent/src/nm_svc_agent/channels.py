"""Internal seam for trusted adapters. Authenticate channel and thread before calling.

Stage the fetched messages with ingest, then dispatch one at a time. Dispatch
orders the staged batch by UTC send time (arrival breaks ties); a message older
than one already dispatched is refused. No background channel worker runs.

Read the outbox head with next_reply and acknowledge after external acceptance.
Use the reply ID as the receiver's idempotency key across send/ack crashes.
"""

import asyncio
from contextlib import closing
from datetime import UTC, datetime
from uuid import uuid4

from nm_core.db import connect, transaction

from .conversations import insert_conversation, key
from .zeta_client import Engine, Problem

_BINDING = (
    "SELECT conversation_id FROM channel_bindings WHERE channel=? AND external_thread=?"
)
_RECEIPTS = """SELECT i.*, coalesce(i.refusal,m.state,'queued') AS state
    FROM channel_inbound i LEFT JOIN messages m ON m.delivery_id=i.delivery_id"""
_OUTBOX = """SELECT m.id, m.text FROM channel_bindings b
    JOIN messages m ON m.conversation_id=b.conversation_id
    WHERE b.channel=? AND b.external_thread=? AND m.role='assistant'
    AND m.rowid>coalesce((SELECT rowid FROM messages WHERE id=b.acknowledged_reply),0)
    ORDER BY m.rowid LIMIT 1"""


def _bounded(value, limit=256):
    if not isinstance(value, str) or not 1 <= len(value) <= limit or "\0" in value:
        raise ValueError("Invalid channel input.")
    value.encode("utf-8")
    return value


def _thread(channel, external_thread):
    return _bounded(channel), _bounded(external_thread)


def _receipt(row):
    return {
        k: row[k]
        for k in ("external_message_id", "conversation_id", "delivery_id", "state")
    }


def _bind(thread):
    with closing(connect("agent")) as db, transaction(db, write=True):
        if row := db.execute(_BINDING, thread).fetchone():
            return row[0]
        id = uuid4().hex
        insert_conversation(db, id, "Channel conversation")
        db.execute(
            "INSERT INTO channel_bindings(channel,external_thread,conversation_id) VALUES (?,?,?)",
            (*thread, id),
        )
        return id


def _ingest(thread, external_message_id, sender, text, sent_at):
    params = (*thread, external_message_id)
    lookup = (
        _RECEIPTS
        + " WHERE i.channel=? AND i.external_thread=? AND i.external_message_id=?"
    )
    with closing(connect("agent")) as db, transaction(db, write=True):
        binding = db.execute(_BINDING, thread).fetchone()
        if row := db.execute(lookup, params).fetchone():
            receipt = _receipt(row)
            return receipt if binding else receipt | {"state": "unbound"}
        id = binding[0] if binding else None
        refusal = None
        if id is None:
            refusal = "unbound"
        elif db.execute(
            _RECEIPTS
            + " WHERE i.conversation_id=? AND i.sent_at>? AND (m.id IS NOT NULL OR i.refusal IS NOT NULL) LIMIT 1",
            (id, sent_at),
        ).fetchone():
            refusal = "late_message"
        db.execute(
            """INSERT INTO channel_inbound
                (channel,external_thread,external_message_id,conversation_id,delivery_id,sender,text,sent_at,refusal)
                VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                *params,
                id,
                str(uuid4()),
                sender,
                text if not refusal else "",
                sent_at,
                refusal,
            ),
        )
        return _receipt(db.execute(lookup, params).fetchone())


def _pending(thread):
    with closing(connect("agent")) as db, transaction(db):
        return db.execute(
            _RECEIPTS
            + f""" WHERE i.conversation_id=({_BINDING})
                AND i.refusal IS NULL AND (m.state IS NULL OR m.state='delivery_unknown')
                AND NOT EXISTS (SELECT 1 FROM conversations WHERE active_delivery IS NOT NULL)
                ORDER BY i.sent_at,i.rowid LIMIT 1""",
            thread,
        ).fetchone()


def _state(delivery):
    with closing(connect("agent")) as db, transaction(db):
        return db.execute(_RECEIPTS + " WHERE i.delivery_id=?", (delivery,)).fetchone()[
            "state"
        ]


def _refuse(delivery, code):
    with closing(connect("agent")) as db, transaction(db, write=True):
        db.execute(
            "UPDATE channel_inbound SET refusal=? WHERE delivery_id=?", (code, delivery)
        )


def _unbind(thread):
    with closing(connect("agent")) as db, transaction(db, write=True):
        db.execute(
            f"""UPDATE channel_inbound SET refusal='unbound'
                WHERE conversation_id=({_BINDING}) AND refusal IS NULL
                AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.delivery_id=channel_inbound.delivery_id)""",
            thread,
        )
        db.execute(
            "DELETE FROM channel_bindings WHERE channel=? AND external_thread=?", thread
        )


def _next_reply(thread):
    with closing(connect("agent")) as db, transaction(db):
        row = db.execute(_OUTBOX, thread).fetchone()
        return {"id": row["id"], "text": row["text"]} if row else None


def _ack_reply(thread, reply_id):
    with closing(connect("agent")) as db, transaction(db, write=True):
        row = db.execute(_OUTBOX, thread).fetchone()
        if not row or row["id"] != reply_id:
            return False
        db.execute(
            "UPDATE channel_bindings SET acknowledged_reply=? WHERE channel=? AND external_thread=?",
            (reply_id, *thread),
        )
        return True


class Channels:
    """One instance per agent app; sender is attribution, not authority."""

    def __init__(self, engine: Engine):
        self._engine = engine
        self._lock = asyncio.Lock()

    async def bind(self, channel, external_thread) -> str:
        async with self._lock:
            return await asyncio.to_thread(_bind, _thread(channel, external_thread))

    async def ingest(
        self, channel, external_thread, external_message_id, sender, text, sent_at
    ):
        if not isinstance(sent_at, datetime) or sent_at.utcoffset() is None:
            raise ValueError("Expected a timezone-aware send time.")
        async with self._lock:
            return await asyncio.to_thread(
                _ingest,
                _thread(channel, external_thread),
                _bounded(external_message_id),
                _bounded(sender),
                _bounded(text, 8000),
                sent_at.astimezone(UTC).isoformat(timespec="microseconds"),
            )

    async def dispatch(self, channel, external_thread):
        """Try the oldest queued message. None means empty, busy or unavailable."""
        async with self._lock:
            row = await asyncio.to_thread(_pending, _thread(channel, external_thread))
            if row is None:
                return None
            receipt = _receipt(row)
            delivery = row["delivery_id"]
            try:
                _, value = await self._engine.submit(
                    row["conversation_id"],
                    row["text"],
                    delivery,
                    key("channel", channel),
                )
                state = value["state"]
            except Problem as exc:
                if exc.status == 503 or exc.code == "turn_running":
                    return None
                state = exc.code
                await asyncio.to_thread(_refuse, delivery, state)
            else:
                if state == "delivery_unknown":
                    state = await asyncio.to_thread(_state, delivery)
            return receipt | {"state": state}

    async def unbind(self, channel, external_thread):
        async with self._lock:
            await asyncio.to_thread(_unbind, _thread(channel, external_thread))

    async def next_reply(self, channel, external_thread):
        return await asyncio.to_thread(_next_reply, _thread(channel, external_thread))

    async def ack_reply(self, channel, external_thread, reply_id):
        return await asyncio.to_thread(
            _ack_reply, _thread(channel, external_thread), _bounded(reply_id)
        )
