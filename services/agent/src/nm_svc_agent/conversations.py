"""Durable inbox and safe transcript projection; transient SSE frames stay in memory."""

import asyncio
import hashlib
import json
from collections import deque
from contextlib import closing
from datetime import UTC, datetime

from nm_core.db import connect, transaction


def now():
    return datetime.now(UTC).isoformat()


def key(*parts):
    return hashlib.sha256(":".join(map(str, parts)).encode()).hexdigest()[:32]


def message(id, role, text, *, delivery_id=None, state=None, tool=None):
    return {
        "id": id,
        "role": role,
        "text": text,
        "created_at": now(),
        "delivery_id": delivery_id,
        "state": state,
        "tool": tool,
    }


EVENT_BLOCK = 1 << 20


class _Database:
    @staticmethod
    def initialize():
        with closing(connect("agent")) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL, zeta_session TEXT,
                    last_event_id INTEGER NOT NULL DEFAULT 0,
                    active_delivery TEXT, engine_instance TEXT
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id),
                    role TEXT NOT NULL, text TEXT NOT NULL, created_at TEXT NOT NULL,
                    delivery_id TEXT UNIQUE, state TEXT, tool TEXT
                );
                CREATE INDEX IF NOT EXISTS messages_conversation ON messages(conversation_id);
                CREATE TABLE IF NOT EXISTS event_ids (ceiling INTEGER NOT NULL);
            """)

    @staticmethod
    def reserve_events():
        # A restart skips the unused part of the previous block. Include IDs
        # issued before block reservation was introduced.
        with closing(connect("agent")) as db, transaction(db, write=True):
            floor = db.execute("""
                SELECT max(
                    coalesce((SELECT ceiling FROM event_ids), 0),
                    coalesce((SELECT max(last_event_id) FROM conversations), 0)
                )
            """).fetchone()[0]
            db.execute("DELETE FROM event_ids")
            db.execute("INSERT INTO event_ids VALUES (?)", (floor + EVENT_BLOCK,))
        return floor

    def rows(self):
        with closing(connect("agent")) as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM conversations ORDER BY updated_at DESC, id"
                )
            ]

    def row(self, id):
        with closing(connect("agent")) as db:
            result = db.execute(
                "SELECT * FROM conversations WHERE id = ?", (id,)
            ).fetchone()
            return dict(result) if result else None

    @staticmethod
    def summary(row):
        return {k: row[k] for k in ("id", "title", "created_at", "updated_at")} | {
            "running": row["active_delivery"] is not None
        }

    def detail(self, id):
        with closing(connect("agent")) as db, transaction(db):
            row = db.execute(
                "SELECT * FROM conversations WHERE id = ?", (id,)
            ).fetchone()
            if row is None:
                return None
            rows = db.execute(
                "SELECT * FROM messages WHERE conversation_id = ? ORDER BY rowid", (id,)
            )
            return self.summary(row) | {
                "last_event_id": row["last_event_id"],
                "messages": [self._message(m) for m in rows],
            }

    @staticmethod
    def _message(row):
        value = dict(row)
        del value["conversation_id"]
        value["tool"] = json.loads(value["tool"]) if value["tool"] else None
        return value

    def delivery(self, id):
        with closing(connect("agent")) as db:
            row = db.execute(
                "SELECT * FROM messages WHERE delivery_id = ?", (id,)
            ).fetchone()
            return (row["conversation_id"], self._message(row)) if row else None

    def start(self, id, session, value, instance):
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute(
                """INSERT INTO conversations (id,title,created_at,updated_at,zeta_session)
                          VALUES (?,'inbox',?,?,?) ON CONFLICT(id) DO UPDATE SET zeta_session=excluded.zeta_session""",
                (id, value["created_at"], value["created_at"], session),
            )
            self._put(db, id, value)
            db.execute(
                "UPDATE conversations SET active_delivery=?, engine_instance=? WHERE id=?",
                (value["delivery_id"], instance, id),
            )
        return [
            (id, "message", value),
            (id, "turn", {"state": "running", "error": None}),
        ]

    def running(self, id, delivery, instance):
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute(
                "UPDATE conversations SET active_delivery=?, engine_instance=? WHERE id=?",
                (delivery, instance, id),
            )
        return [(id, "turn", {"state": "running", "error": None})]

    @staticmethod
    def _put(db, id, value):
        db.execute(
            """INSERT INTO messages (id,conversation_id,role,text,created_at,delivery_id,state,tool)
                      VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE
                      SET text=excluded.text, state=excluded.state, tool=excluded.tool""",
            (
                value["id"],
                id,
                value["role"],
                value["text"],
                value["created_at"],
                value["delivery_id"],
                value["state"],
                json.dumps(value["tool"]) if value["tool"] else None,
            ),
        )
        db.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now(), id))

    def _upsert(self, db, id, value):
        old = db.execute("SELECT * FROM messages WHERE id=?", (value["id"],)).fetchone()
        if old:
            value = value | {"created_at": old["created_at"]}
            if self._message(old) == value:
                return []
        self._put(db, id, value)
        frames = [(id, "tool", value["tool"])] if value["tool"] else []
        return frames + [(id, "message", value)]

    def put(self, id, value):
        with closing(connect("agent")) as db, transaction(db, write=True):
            return self._upsert(db, id, value)

    def confirm(self, delivery):
        if found := self.delivery(delivery):
            id, value = found
            if value["state"] != "sent":
                return self.put(id, value | {"state": "sent"})
        return []

    def idle(self, id, error, notice):
        frames = []
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute(
                "UPDATE conversations SET active_delivery=NULL WHERE id=?", (id,)
            )
            rows = db.execute(
                "SELECT * FROM messages WHERE conversation_id=? AND role='tool'", (id,)
            ).fetchall()
            for row in rows:
                value = self._message(row)
                if value["tool"]["status"] != "running":
                    continue
                value["tool"] |= {"status": "error", "summary": "Tool did not finish"}
                frames.extend(self._upsert(db, id, value))
            if notice:
                frames.extend(self._upsert(db, id, notice))
        return frames + [(id, "turn", {"state": "idle", "error": error})]


class Conversations:
    @classmethod
    async def open(cls):
        db = _Database()
        await asyncio.to_thread(db.initialize)
        return cls(db, await asyncio.to_thread(db.reserve_events))

    def __init__(self, db, floor):
        self._db = db
        self._floor = self._seq = floor
        self._ceiling = floor + EVENT_BLOCK
        self._cursors = {}
        self._publish = asyncio.Lock()
        self.frames = deque(maxlen=1024)
        self.changed = asyncio.Event()

    async def rows(self):
        return await asyncio.to_thread(self._db.rows)

    async def summaries(self):
        return [_Database.summary(row) for row in await self.rows()]

    async def row(self, id):
        return await asyncio.to_thread(self._db.row, id)

    async def detail(self, id):
        # Capture before reading: a concurrent commit can be replayed but not skipped.
        cursor = self._cursors.get(id, self._floor)
        detail = await asyncio.to_thread(self._db.detail, id)
        if detail is not None:
            detail["last_event_id"] = cursor
        return detail

    async def delivery(self, id):
        return await asyncio.to_thread(self._db.delivery, id)

    async def start(self, id, session, value, instance):
        await self._project(self._db.start, id, session, value, instance)

    async def running(self, id, delivery, instance):
        await self._project(self._db.running, id, delivery, instance)

    async def put(self, id, value):
        await self._project(self._db.put, id, value)

    async def confirm(self, delivery):
        await self._project(self._db.confirm, delivery)

    async def idle(self, id, error=None, notice=None):
        await self._project(self._db.idle, id, error, notice)

    async def _project(self, write, *args):
        await self._emit(await asyncio.to_thread(write, *args))

    async def emit(self, id, kind, data):
        await self._emit([(id, kind, data)])

    async def _emit(self, frames):
        if not frames:
            return
        async with self._publish:
            for id, kind, data in frames:
                if self._seq == self._ceiling:
                    self._seq = await asyncio.to_thread(self._db.reserve_events)
                    self._ceiling = self._seq + EVENT_BLOCK
                self._seq += 1
                self._cursors[id] = self._seq
                self.frames.append((id, self._seq, kind, data))
            self.changed.set()
            self.changed = asyncio.Event()

    async def events(self, id, after):
        while True:
            changed = self.changed
            batch = [
                frame for frame in self.frames if frame[0] == id and frame[1] > after
            ]
            for _, seq, kind, data in batch:
                after = seq
                yield f"id: {after}\nevent: {kind}\ndata: {json.dumps(data)}\n\n"
            if not batch:
                try:
                    await asyncio.wait_for(changed.wait(), 15)
                except TimeoutError:
                    yield ": heartbeat\n\n"
