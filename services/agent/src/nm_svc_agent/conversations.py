"""Durable conversations and safe transcript projection."""

import hashlib
import json
import re
from contextlib import closing
from datetime import UTC, datetime
from uuid import uuid4

from nm_core.db import connect, transaction

from .audit import audit, initialize_audit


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


def step_fields(role, stored):
    """The API fields of a row's stored `tool` JSON: a tool step's `tool`, a
    reasoning row's `reasoning` ({provider_summary, clipped}), else none."""
    value = json.loads(stored) if stored else None
    if role == "reasoning":
        return {"tool": None, "reasoning": value}
    # Rows from before approvals were removed also carry an approval_id.
    if value:
        value = {k: v for k, v in value.items() if k != "approval_id"}
    return {"tool": value, "reasoning": None}


ATTACHMENT = ("artifact_id", "name", "mime", "size")


def attachment_fields(value):
    """Fold a row's joined message_attachment columns into `attachment`; a row
    without one has none (the key is absent, as before attachments)."""
    fields = {k: value.pop(k) for k in ATTACHMENT}
    if fields["artifact_id"] is not None:
        value["attachment"] = fields
    return value


def context_label(snapshot):
    if snapshot:
        return {k: snapshot["data"][k] for k in ("kind", "id")} | {
            "label": snapshot["label"]
        }
    return None


_MESSAGES = """SELECT m.*, t.turn, mc.snapshot, i.channel, i.sender,
    a.artifact_id, a.name, a.mime, a.size FROM messages m
    LEFT JOIN message_turns t ON t.message_id=m.id
    LEFT JOIN message_context mc ON mc.message_id=m.id
    LEFT JOIN message_attachment a ON a.message_id=m.id
    LEFT JOIN channel_inbound i ON i.delivery_id=m.delivery_id AND i.conversation_id=m.conversation_id"""
EVENT_BLOCK = 1 << 20


_SUMMARY = """SELECT c.*, coalesce((SELECT substr(text, 1, 200) FROM messages m
    WHERE m.conversation_id=c.id AND m.role IN ('user','assistant') AND m.text<>''
    ORDER BY m.rowid DESC LIMIT 1), '') AS preview FROM conversations c"""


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
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id),
                    role TEXT NOT NULL, text TEXT NOT NULL, created_at TEXT NOT NULL,
                    delivery_id TEXT UNIQUE, state TEXT, tool TEXT
                );
                CREATE INDEX IF NOT EXISTS messages_conversation ON messages(conversation_id);
                CREATE TABLE IF NOT EXISTS message_context (
                    message_id TEXT PRIMARY KEY REFERENCES messages(id), snapshot TEXT NOT NULL
                );
                -- A texted message attachment's artifact: the web shows it as a file.
                CREATE TABLE IF NOT EXISTS message_attachment (
                    message_id TEXT PRIMARY KEY REFERENCES messages(id),
                    artifact_id TEXT NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL,
                    size INTEGER NOT NULL
                );
                -- A step's redacted detail (JSON), read only when the step opens.
                CREATE TABLE IF NOT EXISTS message_detail (
                    message_id TEXT PRIMARY KEY REFERENCES messages(id), detail TEXT NOT NULL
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

            with transaction(db, write=True):
                initialize_audit(db)
                if not any(
                    row[1] == "archived_at"
                    for row in db.execute("PRAGMA table_info(conversations)")
                ):
                    db.execute("ALTER TABLE conversations ADD COLUMN archived_at TEXT")
                # The engine turn a main-thread row belongs to (main_thread._project_turn);
                # older rows and host notes have none. Its own table, so older readers'
                # `m.*` rows keep their shape.
                db.execute(
                    """CREATE TABLE IF NOT EXISTS message_turns (
                    message_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
                    turn TEXT NOT NULL)"""
                )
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
                "messages": [self._message(m) for m in rows],
            }

    @staticmethod
    def _message(row):
        value = dict(row)
        del value["conversation_id"]
        value |= step_fields(value["role"], value["tool"])
        channel, sender = value.pop("channel"), value.pop("sender")
        if channel is not None:
            value["source"] = {"channel": channel, "sender": sender}
        snapshot = value.pop("snapshot")
        value["context"] = context_label(json.loads(snapshot)) if snapshot else None
        return attachment_fields(value)

    @staticmethod
    def audit(id):
        with closing(connect("agent")) as db:
            return audit(db, id)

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
