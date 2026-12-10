"""Durable conversations and safe transcript projection; transient SSE frames stay in memory."""

import asyncio
import hashlib
import json
import re
from collections import deque
from contextlib import closing
from datetime import UTC, datetime
from uuid import uuid4

from nm_core.db import connect, transaction

from .approvals import SCHEMA, audit, initialize_audit, views

DEFAULT_TITLE = "New conversation"


def first_message_title(text):
    excerpt = " ".join(text.split()).removeprefix("# ")
    if not excerpt or excerpt == DEFAULT_TITLE:
        return "First message"
    if len(excerpt) <= 64:
        return excerpt
    cut = excerpt[:64].rpartition(" ")[0]
    return (cut if len(cut) >= 40 else excerpt[:63]) + "…"


def now():
    return datetime.now(UTC).isoformat()


def key(*parts):
    return hashlib.sha256(":".join(map(str, parts)).encode()).hexdigest()[:32]


def insert_conversation(db, id, title):
    at = now()
    db.execute(
        "INSERT INTO conversations(id,title,created_at,updated_at) VALUES (?,?,?,?)",
        (id, title, at, at),
    )


def message(id, role, text, *, delivery_id=None, state=None, tool=None, context=None):
    return {
        "id": id,
        "role": role,
        "text": text,
        "created_at": now(),
        "delivery_id": delivery_id,
        "state": state,
        "tool": tool,
        "context": context,
    }


def context_label(snapshot):
    if snapshot:
        return {k: snapshot["data"][k] for k in ("kind", "id")} | {
            "label": snapshot["label"]
        }
    return None


_MESSAGES = """SELECT m.*, mc.snapshot, i.channel, i.sender FROM messages m
    LEFT JOIN message_context mc ON mc.message_id=m.id
    LEFT JOIN channel_inbound i ON i.delivery_id=m.delivery_id AND i.conversation_id=m.conversation_id"""
EVENT_BLOCK = 1 << 20


_SUMMARY = """SELECT c.*, coalesce((SELECT substr(text, 1, 200) FROM messages m
    WHERE m.conversation_id=c.id AND m.role IN ('user','assistant') AND m.text<>''
    ORDER BY m.rowid DESC LIMIT 1), '') AS preview, (SELECT count(*) FROM approvals a WHERE a.conversation_id=c.id
    AND a.state='pending') AS pending_approvals FROM conversations c"""


def snippet_parts(text, start, end):
    parts, hit = [], False
    for part in re.split(f"({start}|{end})", text):
        if part in (start, end):
            hit = part == start
        elif part:
            parts.append({"text": part, "hit": hit})
    return parts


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
                CREATE TABLE IF NOT EXISTS daily_usage (
                    day TEXT PRIMARY KEY, requests INTEGER NOT NULL DEFAULT 0,
                    input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id),
                    role TEXT NOT NULL, text TEXT NOT NULL, created_at TEXT NOT NULL,
                    delivery_id TEXT UNIQUE, state TEXT, tool TEXT
                );
                CREATE INDEX IF NOT EXISTS messages_conversation ON messages(conversation_id);
                CREATE TABLE IF NOT EXISTS message_context (
                    message_id TEXT PRIMARY KEY REFERENCES messages(id), snapshot TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS event_ids (ceiling INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS channel_bindings (
                    channel TEXT NOT NULL, external_thread TEXT NOT NULL,
                    conversation_id TEXT NOT NULL UNIQUE REFERENCES conversations(id),
                    acknowledged_reply TEXT REFERENCES messages(id),
                    PRIMARY KEY (channel, external_thread)
                );
                CREATE TABLE IF NOT EXISTS channel_inbound (
                    channel TEXT NOT NULL, external_thread TEXT NOT NULL, external_message_id TEXT NOT NULL,
                    conversation_id TEXT REFERENCES conversations(id), delivery_id TEXT NOT NULL UNIQUE,
                    sender TEXT NOT NULL, text TEXT NOT NULL, sent_at TEXT NOT NULL, refusal TEXT,
                    PRIMARY KEY (channel, external_thread, external_message_id)
                );
                CREATE INDEX IF NOT EXISTS channel_inbound_order ON channel_inbound(conversation_id, sent_at);
            """)

            db.executescript(SCHEMA)
            with transaction(db, write=True):
                initialize_audit(db)
                if not any(
                    row[1] == "archived_at"
                    for row in db.execute("PRAGMA table_info(conversations)")
                ):
                    db.execute("ALTER TABLE conversations ADD COLUMN archived_at TEXT")
                db.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS message_text USING fts5(text)"
                )
                # Slice 1 can still write without the index; catch up on roll-forward.
                db.execute("""DELETE FROM message_text WHERE NOT EXISTS (
                    SELECT 1 FROM messages m WHERE m.rowid=message_text.rowid AND m.text=message_text.text
                )""")
                db.execute("""INSERT INTO message_text(rowid,text)
                    SELECT m.rowid,m.text FROM messages m LEFT JOIN message_text f ON f.rowid=m.rowid
                    WHERE m.role IN ('user','assistant') AND f.rowid IS NULL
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

    def summaries(self, archived, q):
        archived_clause = (
            "c.archived_at IS NOT NULL" if archived else "c.archived_at IS NULL"
        )
        with closing(connect("agent")) as db, transaction(db):
            if q is None:
                return [
                    self.summary(row)
                    for row in db.execute(
                        f"{_SUMMARY} WHERE {archived_clause} ORDER BY c.updated_at DESC, c.id"
                    )
                ]
            terms = re.findall(r"[^\W_]+", q)
            if not terms:
                return []
            query = " ".join(f'"{term}"*' for term in terms)
            marker = uuid4().hex
            start, end = f"{marker}START", f"{marker}END"
            matches = db.execute(
                f"""
                WITH hits AS MATERIALIZED (
                    SELECT m.conversation_id, m.id,
                        snippet(message_text, 0, ?, ?, '…', 24) AS excerpt,
                        rank AS score
                    FROM message_text JOIN messages m ON m.rowid=message_text.rowid
                    WHERE message_text MATCH ?
                ), best AS (
                    SELECT *, row_number() OVER (PARTITION BY conversation_id ORDER BY score,id) AS choice
                    FROM hits
                )
                SELECT listed.*, best.id AS message_id, best.excerpt
                FROM best JOIN ({_SUMMARY}) listed ON listed.id=best.conversation_id
                WHERE choice=1 AND {archived_clause.replace("c.", "listed.")} ORDER BY score,listed.id LIMIT 50
            """,
                (start, end, query),
            )
            return [
                self.summary(row)
                | {
                    "match": {
                        "message_id": row["message_id"],
                        "snippet": snippet_parts(row["excerpt"][:8000], start, end),
                    }
                }
                for row in matches
            ]

    def create(self, title):
        id = uuid4().hex
        with closing(connect("agent")) as db, transaction(db, write=True):
            insert_conversation(db, id, title)
            return self.summary(
                db.execute(f"{_SUMMARY} WHERE c.id=?", (id,)).fetchone()
            )

    def patch(self, id, title, archived):
        with closing(connect("agent")) as db, transaction(db, write=True):
            if title is not None:
                db.execute(
                    "UPDATE conversations SET title=?,updated_at=? WHERE id=?",
                    (title, now(), id),
                )
            else:
                db.execute(
                    "UPDATE conversations SET archived_at=CASE WHEN ? THEN coalesce(archived_at,?) END WHERE id=?",
                    (archived, now(), id),
                )
            row = db.execute(f"{_SUMMARY} WHERE c.id=?", (id,)).fetchone()
            return self.summary(row) if row else None

    def row(self, id):
        with closing(connect("agent")) as db:
            result = db.execute(
                "SELECT * FROM conversations WHERE id = ?", (id,)
            ).fetchone()
            return dict(result) if result else None

    @staticmethod
    def summary(row):
        return {k: row[k] for k in ("id", "title", "created_at", "updated_at")} | {
            "running": row["active_delivery"] is not None,
            "archived_at": row["archived_at"],
            "preview": row["preview"],
            "pending_approvals": row["pending_approvals"],
        }

    def detail(self, id):
        with closing(connect("agent")) as db, transaction(db):
            row = db.execute(f"{_SUMMARY} WHERE c.id=?", (id,)).fetchone()
            if row is None:
                return None
            rows = db.execute(
                f"{_MESSAGES} WHERE m.conversation_id = ? ORDER BY m.rowid", (id,)
            )
            return self.summary(row) | {
                "last_event_id": row["last_event_id"],
                "approvals": views(db, conversation=id),
                "messages": [self._message(m) for m in rows],
            }

    @staticmethod
    def _message(row):
        value = dict(row)
        del value["conversation_id"]
        value["tool"] = (
            ({"approval_id": None} | json.loads(value["tool"]))
            if value["tool"]
            else None
        )
        channel, sender = value.pop("channel"), value.pop("sender")
        if channel is not None:
            value["source"] = {"channel": channel, "sender": sender}
        snapshot = value.pop("snapshot")
        value["context"] = context_label(json.loads(snapshot)) if snapshot else None
        return value

    @staticmethod
    def pending():
        with closing(connect("agent")) as db:
            return views(db)

    @staticmethod
    def audit(id):
        with closing(connect("agent")) as db:
            return audit(db, id)

    def delivery(self, id):
        with closing(connect("agent")) as db:
            row = db.execute(f"{_MESSAGES} WHERE m.delivery_id = ?", (id,)).fetchone()
            return (row["conversation_id"], self._message(row)) if row else None

    def snapshot(self, message_id):
        with closing(connect("agent")) as db:
            return json.loads(
                db.execute(
                    "SELECT snapshot FROM message_context WHERE message_id=?",
                    (message_id,),
                ).fetchone()[0]
            )

    @staticmethod
    def daily(day):
        with closing(connect("agent")) as db:
            row = db.execute(
                "SELECT requests,input_tokens,output_tokens FROM daily_usage WHERE day=?",
                (day,),
            ).fetchone()
            return tuple(row) if row else (0, 0, 0)

    @staticmethod
    def _prune_daily(db):
        db.execute(
            "DELETE FROM daily_usage WHERE day < coalesce((SELECT day FROM daily_usage ORDER BY day DESC LIMIT 1 OFFSET 31), '')"
        )

    def tokens(self, day, input_tokens, output_tokens):
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute(
                """INSERT INTO daily_usage(day,input_tokens,output_tokens) VALUES (?,?,?)
                       ON CONFLICT(day) DO UPDATE SET input_tokens=input_tokens+excluded.input_tokens,
                       output_tokens=output_tokens+excluded.output_tokens""",
                (day, input_tokens, output_tokens),
            )
            self._prune_daily(db)

    @staticmethod
    def bind_session(id, session):
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute(
                "UPDATE conversations SET zeta_session=? WHERE id=?", (session, id)
            )

    def start(self, id, session, value, instance, snapshot, initial_title):
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute(
                """INSERT INTO conversations (id,title,created_at,updated_at,zeta_session)
                          VALUES (?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET zeta_session=excluded.zeta_session""",
                (id, initial_title, value["created_at"], value["created_at"], session),
            )
            self._put(db, id, value)
            source = db.execute(
                "SELECT channel,sender FROM channel_inbound WHERE delivery_id=? AND conversation_id=?",
                (value["delivery_id"], id),
            ).fetchone()
            if source:
                value = value | {"source": dict(source)}
            db.execute(
                """INSERT INTO daily_usage(day,requests) VALUES (?,1)
                       ON CONFLICT(day) DO UPDATE SET requests=requests+1""",
                (value["created_at"][:10],),
            )
            self._prune_daily(db)
            if snapshot:
                db.execute(
                    "INSERT INTO message_context(message_id,snapshot) VALUES (?,?)",
                    (value["id"], json.dumps(snapshot)),
                )
            db.execute(
                "UPDATE conversations SET active_delivery=?, engine_instance=? WHERE id=?",
                (value["delivery_id"], instance, id),
            )
        return [
            *([(id, "message", value)] if snapshot is None else []),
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
        if value["role"] in ("user", "assistant"):
            rowid = db.execute(
                "SELECT rowid FROM messages WHERE id=?", (value["id"],)
            ).fetchone()[0]
            db.execute(
                "INSERT OR REPLACE INTO message_text(rowid,text) VALUES (?,?)",
                (rowid, value["text"]),
            )
        db.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now(), id))

    def _upsert(self, db, id, value):
        old = db.execute(f"{_MESSAGES} WHERE m.id=?", (value["id"],)).fetchone()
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

    def propose(self, id, value, proposal, *args):
        with closing(connect("agent")) as db, transaction(db, write=True):
            approval_frames = proposal(db, *args)
            return self._upsert(db, id, value) + approval_frames

    def confirm(self, delivery):
        with closing(connect("agent")) as db, transaction(db, write=True):
            row = db.execute(
                f"{_MESSAGES} WHERE m.delivery_id=?", (delivery,)
            ).fetchone()
            if row is None or row["state"] == "sent":
                return []
            id, value = row["conversation_id"], self._message(row)
            title = first_message_title(value["text"])
            renamed = db.execute(
                """UPDATE conversations SET title=? WHERE id=? AND title=?
                   AND NOT EXISTS (SELECT 1 FROM messages
                                   WHERE conversation_id=? AND role='user' AND state='sent')""",
                (title, id, DEFAULT_TITLE, id),
            ).rowcount
            frames = self._upsert(db, id, value | {"state": "sent"})
            return frames + ([(id, "title", {"title": title})] if renamed else [])

    def idle(self, id, error, notice, rejected, engine_rejected):
        frames = []
        with closing(connect("agent")) as db, transaction(db, write=True):
            if engine_rejected:
                db.execute(
                    "UPDATE channel_inbound SET refusal='engine_rejected' WHERE delivery_id=?",
                    (engine_rejected,),
                )
            db.execute(
                "UPDATE conversations SET active_delivery=NULL WHERE id=?", (id,)
            )
            if rejected:
                row = db.execute(
                    "SELECT id,rowid FROM messages WHERE delivery_id=?", (rejected,)
                ).fetchone()
                db.execute(
                    "DELETE FROM message_context WHERE message_id=?", (row["id"],)
                )
                db.execute("DELETE FROM message_text WHERE rowid=?", (row["rowid"],))
                db.execute("DELETE FROM messages WHERE id=?", (row["id"],))
            rows = db.execute(
                f"{_MESSAGES} WHERE m.conversation_id=? AND m.role='tool'", (id,)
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

    async def summaries(self, archived=False, q=None):
        return await asyncio.to_thread(self._db.summaries, archived, q)

    async def create(self, title):
        return await asyncio.to_thread(self._db.create, title)

    async def patch(self, id, title, archived):
        return await asyncio.to_thread(self._db.patch, id, title, archived)

    async def row(self, id):
        return await asyncio.to_thread(self._db.row, id)

    async def detail(self, id):
        # Capture before reading: a concurrent commit can be replayed but not skipped.
        cursor = self._cursors.get(id, self._floor)
        detail = await asyncio.to_thread(self._db.detail, id)
        if detail is not None:
            detail["last_event_id"] = cursor
        return detail

    async def pending(self):
        return await asyncio.to_thread(self._db.pending)

    async def audit(self, id):
        return await asyncio.to_thread(self._db.audit, id)

    async def delivery(self, id):
        return await asyncio.to_thread(self._db.delivery, id)

    async def snapshot(self, message_id):
        return await asyncio.to_thread(self._db.snapshot, message_id)

    async def daily(self, day):
        return await asyncio.to_thread(self._db.daily, day)

    async def tokens(self, day, *counts):
        await asyncio.to_thread(self._db.tokens, day, *counts)

    async def bind_session(self, id, session):
        await asyncio.to_thread(self._db.bind_session, id, session)

    async def start(
        self, id, session, value, instance, snapshot=None, initial_title="inbox"
    ):
        await self._project(
            self._db.start, id, session, value, instance, snapshot, initial_title
        )

    async def running(self, id, delivery, instance):
        await self._project(self._db.running, id, delivery, instance)

    async def put(self, id, value):
        await self._project(self._db.put, id, value)

    async def propose(self, id, value, proposal, *args):
        await self._project(self._db.propose, id, value, proposal, *args)

    async def confirm(self, delivery):
        await self._project(self._db.confirm, delivery)

    async def idle(
        self, id, error=None, notice=None, *, rejected=None, engine_rejected=None
    ):
        await self._project(self._db.idle, id, error, notice, rejected, engine_rejected)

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
