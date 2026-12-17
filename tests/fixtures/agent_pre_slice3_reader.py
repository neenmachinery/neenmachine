"""Pre-slice SQLite contract, pinned to d4683d182951a2c45ff612ffcb41e59c7b0d568a.

Only the exercised database methods from conversations.py and approvals.py are
copied. Async publication is not part of this fixture. The local `now` binding
replaces the original relative imports where the two excerpts are joined.
Never import the current agent reader here.
"""

import json
import sys
from contextlib import closing
from datetime import UTC, datetime

from nm_core.db import connect, transaction


def now():
    return datetime.now(UTC).isoformat()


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


SCHEMA = """
CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id),
    session TEXT NOT NULL, request TEXT NOT NULL, delivery TEXT NOT NULL,
    digest TEXT NOT NULL, tool TEXT NOT NULL, read_tool TEXT NOT NULL,
    state TEXT NOT NULL, view TEXT NOT NULL, intent TEXT, actor TEXT,
    UNIQUE(session, delivery, request)
);
CREATE INDEX IF NOT EXISTS approvals_conversation ON approvals(conversation_id, state);
"""


AUDIT_TABLE = """
CREATE TABLE IF NOT EXISTS audit_events (
    id TEXT PRIMARY KEY, at TEXT NOT NULL, type TEXT NOT NULL, tool TEXT NOT NULL,
    summary TEXT NOT NULL, approval_id TEXT REFERENCES approvals(id),
    decision TEXT, result TEXT, delivery_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL, session TEXT NOT NULL, revision TEXT, actor TEXT
);
"""


def initialize_audit(db):
    if any(
        c[1] == "approval_id" and c[3]
        for c in db.execute("PRAGMA table_info(audit_events)")
    ):
        db.execute("ALTER TABLE audit_events RENAME TO audit_events_old")
        db.execute(AUDIT_TABLE)
        db.execute(
            "INSERT INTO audit_events SELECT * FROM audit_events_old ORDER BY rowid"
        )
        db.execute("DROP TABLE audit_events_old")
    else:
        db.execute(AUDIT_TABLE)
    db.execute(
        "CREATE INDEX IF NOT EXISTS audit_conversation ON audit_events(conversation_id)"
    )


def views(db, *, conversation=None):
    rows = (
        db.execute(
            "SELECT view FROM approvals WHERE conversation_id=? ORDER BY rowid",
            (conversation,),
        )
        if conversation is not None
        else db.execute(
            "SELECT view FROM approvals WHERE state='pending' ORDER BY rowid"
        )
    )
    return [json.loads(row[0]) for row in rows]


def audit(db, id):
    return [
        dict(row)
        for row in reversed(
            db.execute(
                """
        SELECT id,at,type,tool,summary,approval_id,decision,result,delivery_id
        FROM audit_events WHERE conversation_id=? ORDER BY rowid DESC LIMIT 200
    """,
                (id,),
            ).fetchall()
        )
    ]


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

    def propose(self, id, value, proposal, *args):
        with closing(connect("agent")) as db, transaction(db, write=True):
            approval_frames = proposal(db, *args)
            return self._upsert(db, id, value) + approval_frames


class Approvals:
    def __init__(self, store, revision):
        self.store, self.revision = store, revision

    @staticmethod
    def _write(operation, args):
        with closing(connect("agent")) as db, transaction(db, write=True):
            return operation(db, *args)

    def record(
        self,
        db,
        row,
        kind,
        *,
        decision=None,
        result=None,
        summary=None,
        unprompted=False,
    ):
        db.execute(
            """INSERT OR IGNORE INTO audit_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                f"{row['id']}:{kind}",
                now(),
                kind,
                row["tool"],
                summary or json.loads(row["view"])["action"],
                None if unprompted else row["id"],
                decision,
                result,
                row["delivery"],
                row["conversation_id"],
                row["session"],
                self.revision,
                row["actor"],
            ),
        )

    def proposal(self, db, view, session, request, delivery, digest, read_tool):
        inserted = db.execute(
            """INSERT OR IGNORE INTO approvals
            (id,conversation_id,session,request,delivery,digest,tool,read_tool,state,view)
            VALUES (?,?,?,?,?,?,?,?,'pending',?) RETURNING *""",
            (
                view["id"],
                view["conversation_id"],
                session,
                request,
                delivery,
                digest,
                view["tool"],
                read_tool,
                json.dumps(view),
            ),
        ).fetchone()
        if inserted:
            self.record(db, inserted, "proposal")
            return [(view["conversation_id"], "approval", view)]
        return []

    @staticmethod
    def intent(db, id, session, delivery, decision, actor):
        row = db.execute(
            """UPDATE approvals SET intent=?, actor=?
            WHERE id=? AND session=? AND delivery=? AND state='pending' AND intent IS NULL
                AND (?='deny' OR NOT EXISTS (SELECT 1 FROM approvals a WHERE a.session=?
                    AND a.delivery=? AND a.id<>? AND (a.intent='approve' OR a.state='approved')
                    AND NOT EXISTS (SELECT 1 FROM audit_events e WHERE e.id=a.id || ':result')))
            RETURNING request""",
            (decision, actor, id, session, delivery, decision, session, delivery, id),
        ).fetchone()
        return (row["request"] if row else None), []

    def resolve(self, db, id, state):
        row = db.execute("SELECT * FROM approvals WHERE id=?", (id,)).fetchone()
        if row is None:
            return None, []
        view = json.loads(row["view"])
        if row["state"] != "pending" and not (
            row["state"] == "approved" and state == "stale"
        ):
            return view, []
        view.update(state=state, decided_at=view["decided_at"] or now())
        db.execute(
            "UPDATE approvals SET state=?,view=? WHERE id=?",
            (state, json.dumps(view), id),
        )
        if state != "stale":
            self.record(db, row, "decision", decision=state)
            if state != "approved":
                self.record(db, row, "result", result="not_run")
        return view, [view]

    def claim(self, db, conversation, tool, digest):
        rows = db.execute(
            """SELECT a.* FROM approvals a JOIN conversations c ON c.id=a.conversation_id
            WHERE c.id=? AND a.delivery=c.active_delivery AND a.tool=? AND a.digest=?
              AND a.state='approved' AND NOT EXISTS (SELECT 1 FROM audit_events e WHERE e.id=a.id || ':result')
            LIMIT 2""",
            (conversation, tool, digest),
        ).fetchall()
        if len(rows) != 1:
            return None, []
        row = rows[0]
        if db.execute(
            "SELECT 1 FROM audit_events WHERE id=?", (f"{row['id']}:dispatched",)
        ).fetchone():
            return None, []
        self.record(db, row, "dispatched")
        return row["id"], []

    def result(self, db, id, result):
        row = db.execute("SELECT * FROM approvals WHERE id=?", (id,)).fetchone()
        if row is None or row["state"] not in ("approved", "stale"):
            return None, []
        summary = None
        if result == "unknown":
            summary = f"outcome unknown: read {row['read_tool']} before trying again"
        elif result == "stale":
            summary = f"conflict: repeat {row['read_tool']} before trying again"
        self.record(db, row, "result", result=result, summary=summary)
        return self.resolve(db, id, "stale") if result == "stale" else (None, [])


def check_rollback(conversation, main, settled):
    db = _Database()
    db.initialize()
    db.reserve_events()
    journal = Approvals(db, "legacy-pin")
    assert db.daily("2040-01-01") == (2, 24, 6)
    assert not db.pending()
    assert db.detail(conversation)["messages"][0]["text"] == "legacy transcript"
    assert db.row(conversation)["zeta_session"] == "legacy-session"
    assert [(v["id"], v["state"]) for v in db.detail(conversation)["approvals"]] == [
        ("legacy-before", "approved"),
        ("legacy-migrated", "approved"),
    ]
    assert [(v["id"], v["state"]) for v in db.detail(main)["approvals"]] == [
        (settled, "denied")
    ]
    assert [
        (r["type"], r["result"]) for r in db.audit(main) if r["approval_id"] == settled
    ] == [("proposal", None), ("decision", None), ("result", "not_run")]

    msg = message(
        "msg-rollback", "user", "legacy transcript", delivery_id="delivery-rollback"
    )
    msg["created_at"] = "2040-01-01T00:00:00Z"
    db.start(conversation, "legacy-session", msg, "engine", None, "Legacy")
    db.tokens("2040-01-01", 12, 3)
    assert db.daily("2040-01-01") == (3, 36, 9)
    assert db.detail(conversation)["messages"][-1] == msg
    id = "legacy-rollback"
    view = {
        "id": id,
        "conversation_id": conversation,
        "tool": "legacy.write",
        "action": "Legacy mutation",
        "call_id": id,
        "created_at": msg["created_at"],
        "state": "pending",
        "decided_at": None,
    }
    db.propose(
        conversation,
        message(id, "tool", "legacy write"),
        journal.proposal,
        view,
        "legacy-session",
        id,
        "delivery-rollback",
        "legacy-digest",
        "legacy.read",
    )
    assert db.pending() == [view]
    assert (
        journal._write(
            journal.intent,
            (id, "legacy-session", "delivery-rollback", "approve", "a" * 64),
        )[0]
        == id
    )
    assert journal._write(journal.resolve, (id, "approved"))[0]["state"] == "approved"
    assert (
        journal._write(journal.claim, (conversation, "legacy.write", "legacy-digest"))[
            0
        ]
        == id
    )
    journal._write(journal.result, (id, "done"))
    assert not db.pending()
    assert [
        (r["type"], r["result"])
        for r in db.audit(conversation)
        if r["approval_id"] == id
    ] == [
        ("proposal", None),
        ("decision", None),
        ("dispatched", None),
        ("result", "done"),
    ]


if __name__ == "__main__":
    check_rollback(*sys.argv[1:])
