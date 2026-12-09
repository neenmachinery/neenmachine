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


class Conversations:
    def __init__(self):
        self.frames = deque(maxlen=1024)
        self.changed = asyncio.Event()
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
            """)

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
        self.emit(id, "message", value)
        self.emit(id, "turn", {"state": "running", "error": None})

    def running(self, id, delivery, instance):
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute(
                "UPDATE conversations SET active_delivery=?, engine_instance=? WHERE id=?",
                (delivery, instance, id),
            )
        self.emit(id, "turn", {"state": "running", "error": None})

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

    def put(self, id, value):
        with closing(connect("agent")) as db, transaction(db, write=True):
            old = db.execute(
                "SELECT * FROM messages WHERE id=?", (value["id"],)
            ).fetchone()
            if old:
                value["created_at"] = old["created_at"]
                if self._message(old) == value:
                    return
            self._put(db, id, value)
        if value["tool"]:
            self.emit(id, "tool", value["tool"])
        self.emit(id, "message", value)

    def confirm(self, delivery):
        if found := self.delivery(delivery):
            id, value = found
            self.put(id, value | {"state": "sent"})

    def idle(self, id, error=None):
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute(
                "UPDATE conversations SET active_delivery=NULL WHERE id=?", (id,)
            )
        for value in self.detail(id)["messages"]:
            if (tool := value["tool"]) and tool["status"] == "running":
                self.put(
                    id,
                    value
                    | {
                        "tool": tool
                        | {"status": "error", "summary": "Tool did not finish"}
                    },
                )
        self.emit(id, "turn", {"state": "idle", "error": error})

    def emit(self, id, kind, data):
        with closing(connect("agent")) as db, transaction(db, write=True):
            seq = db.execute(
                "UPDATE conversations SET last_event_id=last_event_id+1 WHERE id=? RETURNING last_event_id",
                (id,),
            ).fetchone()[0]
        self.frames.append((id, seq, kind, data))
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
