"""Durable audit of every nm_write and of every refused approval request.

A write's `dispatched` row commits before its effect; a `dispatched` row
without a `result` row is an action whose outcome is unknown.
"""

# approval_id and decision are legacy columns: rows from before approvals were
# removed keep them, and new rows leave them NULL.
AUDIT_TABLE = """
CREATE TABLE IF NOT EXISTS audit_events (
    id TEXT PRIMARY KEY, at TEXT NOT NULL, type TEXT NOT NULL, tool TEXT NOT NULL,
    summary TEXT NOT NULL, approval_id TEXT,
    decision TEXT, result TEXT, delivery_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL, session TEXT NOT NULL, revision TEXT, actor TEXT
);
"""

RESULTS = {
    None: "done",
    "conflict": "stale",
    "outcome_unknown": "unknown",
    "result_too_large": "unknown",
}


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


def record(db, id, kind, scope, *, tool, summary, revision, result=None, actor=None):
    """Insert one audit row once; `scope` is (conversation, session, delivery).
    `actor` is None for the agent's writes and `operator` for the web's."""
    from .conversations import now

    conversation, session, delivery = scope
    db.execute(
        """INSERT OR IGNORE INTO audit_events
        (id,at,type,tool,summary,result,delivery_id,conversation_id,session,revision,actor)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (
            f"{id}:{kind}",
            now(),
            kind,
            tool,
            summary,
            result,
            delivery,
            conversation,
            session,
            revision,
            actor,
        ),
    )


def result_summary(result, read_after):
    if result == "unknown":
        return f"Action outcome unknown: read {read_after} before trying again"
    if result == "stale":
        return f"Conflict: read {read_after} before trying again"
    return "Action finished"


async def execute(effect, settle):
    """Await `effect()`, the write. The dispatched row commits before this call;
    a lost result is unknown."""
    result = "unknown"
    try:
        value = await effect()
        code = value.get("error") if isinstance(value, dict) else None
        result = RESULTS.get(code, "failed")
        return value
    finally:
        await settle(result)
