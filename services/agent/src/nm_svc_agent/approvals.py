"""Durable Zeta approval projection and one-way mutation dispatch journal."""

import asyncio
import hashlib
import json
import re
from contextlib import closing
from dataclasses import dataclass

from nm_core.db import connect, transaction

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

GENERALIZED = """CREATE TABLE IF NOT EXISTS approval_presenters (
    id TEXT PRIMARY KEY REFERENCES approvals(id), presenter TEXT NOT NULL,
    event_id TEXT NOT NULL REFERENCES main_thread_events(id),
    authority TEXT NOT NULL CHECK (authority='interactive'), action TEXT NOT NULL
)"""


async def execute(registry, validated, id, settle):
    """The dispatch commit precedes this call; lost results never permit a repeat."""
    result = "unknown"
    try:
        value = await asyncio.to_thread(registry.execute_write, validated, id)
        code = value.get("error") if isinstance(value, dict) else None
        result = {
            None: "done",
            "conflict": "stale",
            "outcome_unknown": "unknown",
            "result_too_large": "unknown",
            "not_enrolled": "not_enrolled",
        }.get(code, "failed")
        return value
    finally:
        await settle(result)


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


class Approvals:
    def __init__(self, store, revision):
        self.store, self.revision = store, revision

    async def write(self, operation, *args):
        value, frames = await asyncio.to_thread(self._write, operation, args)
        for event in frames:
            await self.store.emit(event["conversation_id"], "approval", event)
        return value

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
        from .conversations import now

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

    def record_tool(
        self,
        db,
        id,
        conversation,
        session,
        delivery,
        tool,
        kind,
        result=None,
        read_after=None,
    ):
        row = {
            "id": id,
            "tool": tool,
            "delivery": delivery,
            "conversation_id": conversation,
            "session": session,
            "actor": None,
        }
        summary = {
            "tool": "Tool called",
            "dispatched": "Action dispatched",
            "result": "Action finished",
        }[kind]
        if result == "unknown":
            summary = "Action outcome unknown"
        if read_after:
            summary += f": read {read_after} before trying again"
        self.record(db, row, kind, result=result, summary=summary, unprompted=True)
        return None, []

    def proposal(
        self, db, view, session, request, delivery, digest, read_tool, *, event_id=None
    ):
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
            if event_id is not None:
                db.execute(
                    "INSERT INTO approval_presenters VALUES (?,?,?,?,?)",
                    (
                        view["id"],
                        "nm_write",
                        event_id,
                        "interactive",
                        view["tool"],
                    ),
                )
            self.record(db, inserted, "proposal")
            return [(view["conversation_id"], "approval", view)]
        return []

    def denied_proposal(self, db, conversation, session, delivery, request):
        self.record(
            db,
            {
                "id": request,
                "tool": "nm_write",
                "delivery": delivery,
                "conversation_id": conversation,
                "session": session,
                "actor": None,
            },
            "proposal_denied",
            result="not_run",
            summary="Proposal outside active write authority",
            unprompted=True,
        )

    @staticmethod
    def generalized(db, conversation):
        return db.execute(
            """SELECT a.*,p.event_id FROM approvals a
            JOIN approval_presenters p USING(id) WHERE conversation_id=? ORDER BY a.rowid""",
            (conversation,),
        ).fetchall()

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
        from .conversations import now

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

    def claim(self, db, conversation, tool, digest, *, scope=None):
        rows = db.execute(
            """SELECT a.* FROM approvals a JOIN conversations c ON c.id=a.conversation_id
            WHERE c.id=? AND a.tool=? AND a.digest=?
              AND ((? IS NULL AND a.delivery=c.active_delivery) OR a.id=?)
              AND a.state='approved' AND NOT EXISTS (SELECT 1 FROM audit_events e WHERE e.id=a.id || ':result')
            LIMIT 2""",
            (conversation, tool, digest, scope, scope),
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

    def tool_ended(self, db, id):
        # A canceled MCP call may never return to this API even while Zeta finishes the turn.
        dispatched = db.execute(
            "SELECT 1 FROM audit_events WHERE id=?", (f"{id}:dispatched",)
        ).fetchone()
        return self.result(db, id, "unknown" if dispatched else "not_run")

    def settle(self, db, conversation=None, delivery=None, restarted=False):
        frames = []
        rows = db.execute(
            """SELECT a.id,a.state,d.id AS dispatched FROM approvals a
            LEFT JOIN audit_events d ON d.id=a.id || ':dispatched'
            WHERE NOT EXISTS (SELECT 1 FROM audit_events r WHERE r.id=a.id || ':result')
            AND ((? IS NULL AND d.id IS NOT NULL) OR (a.conversation_id=? AND a.delivery=?))
        """,
            (conversation, conversation, delivery),
        ).fetchall()
        for row in rows:
            if row["state"] == "pending":
                _, updated = self.resolve(
                    db, row["id"], "engine_restarted" if restarted else "expired"
                )
            else:
                _, updated = self.result(
                    db, row["id"], "unknown" if row["dispatched"] else "not_run"
                )
            frames.extend(updated)
        from .conversations import now

        db.execute(
            """INSERT OR IGNORE INTO audit_events
            SELECT substr(id, 1, length(id)-length(':dispatched')) || ':result',
                ?, 'result', tool, 'Action outcome unknown', NULL, NULL, 'unknown',
                delivery_id, conversation_id, session, revision, actor
            FROM audit_events d WHERE d.type='dispatched' AND d.approval_id IS NULL
                AND (? IS NULL OR (d.conversation_id=? AND d.delivery_id=?))
                AND NOT EXISTS (SELECT 1 FROM audit_events r
                    WHERE r.id=substr(d.id, 1, length(d.id)-length(':dispatched')) || ':result')""",
            (now(), conversation, conversation, delivery),
        )
        return None, frames

    @staticmethod
    def _lookup(query, args):
        with closing(connect("agent")) as db:
            row = db.execute(query, args).fetchone()
            return row[0] if row else None

    async def pending_intent(self, id):
        return await asyncio.to_thread(
            self._lookup,
            "SELECT intent FROM approvals WHERE id=? AND state='pending'",
            (id,),
        )

    async def for_call(self, conversation, call):
        return await asyncio.to_thread(
            self._lookup,
            """SELECT id FROM approvals
            WHERE conversation_id=? AND json_extract(view,'$.call_id')=?""",
            (conversation, call),
        )

    async def unknown(self, conversation, name, digest):
        return await asyncio.to_thread(
            self._lookup,
            """SELECT 1 FROM approvals a
            JOIN audit_events r ON r.id=a.id || ':result' AND r.result='unknown'
            JOIN conversations c ON c.id=a.conversation_id AND c.active_delivery=a.delivery
            WHERE c.id=? AND a.tool=? AND a.digest=? LIMIT 1""",
            (conversation, name, digest),
        )

    def builtin_proposal(
        self, db, view, session, request, delivery, digest, *, event_id
    ):
        """A built-in tool card: zeta runs the tool itself after an approve."""
        frames = self.proposal(
            db, view, session, request, delivery, digest, "", event_id=event_id
        )
        db.execute(
            "UPDATE approval_presenters SET presenter='builtin' WHERE id=?",
            (view["id"],),
        )
        return frames

    def denied_tool(self, db, conversation, session, delivery, request, tool):
        self.record(
            db,
            {
                "id": request,
                "tool": tool,
                "delivery": delivery,
                "conversation_id": conversation,
                "session": session,
                "actor": None,
            },
            "proposal_denied",
            result="not_run",
            summary="Tool call outside active approval authority",
            unprompted=True,
        )

    def builtin_ended(self, db, id, ran, still_pending):
        """Tool end of an approved built-in, from its history tool result.

        `ran` is "done" or "failed" once the call's result is in history. An
        approved call whose turn ended without a result has an unknown outcome.
        """
        row = db.execute("SELECT * FROM approvals WHERE id=?", (id,)).fetchone()
        if (
            row is None
            or db.execute(
                "SELECT 1 FROM audit_events WHERE id=?", (f"{id}:result",)
            ).fetchone()
        ):
            return
        if row["state"] == "pending" and not still_pending:
            self.resolve(db, id, "expired")
        elif row["state"] == "approved" and (ran or not still_pending):
            summary = {
                "done": "Tool finished",
                "failed": "Tool failed",
            }.get(ran, "Tool outcome unknown")
            self.record(db, row, "result", result=ran or "unknown", summary=summary)


# Built-in zeta tools a direct web delivery may ask to run, each with the
# argument zeta matches approval rules against (zeta 6074db776a, the
# approval_subject of each tool's registration). `run_background` is the
# background start. Every other built-in, including `agent`, is denied.
BUILTIN_SUBJECTS = {
    "bash": "command",
    "run_background": "command",
    "write": "path",
    "edit": "path",
    "fetch": "url",
}
_BUILTIN_ARGUMENTS = {
    "bash": {"command", "cmd", "cwd", "timeout", "max_output"},
    "run_background": {"command", "cwd"},
    "write": {"path", "content", "create_parents"},
    "edit": {"path", "old_string", "new_string", "edits"},
    "fetch": {"url", "max_bytes", "offset"},
}
MAX_BUILTIN_ARGUMENTS = 256 * 1024  # canonical JSON bytes
PREVIEW_LIMIT = 2000
REDACTED = "[redacted]"
_SECRETS = (
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?"
            r"(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
        ),
        REDACTED,
    ),
    (
        re.compile(
            r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}"
            r"|github_pat_[A-Za-z0-9_]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}"
            r"|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}|glpat-[A-Za-z0-9_-]{20,})"
        ),
        REDACTED,
    ),
    (re.compile(r"(?i)\b(authorization\s*:\s*)[^\s'\"]+(?:\s+[^\s'\"]+)?"), None),
    (re.compile(r"(?i)\b((?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{8,}"), None),
    (re.compile(r"(://)[^/\s:@]+:[^/\s@]+(@)"), None),
    (
        re.compile(
            r"(?i)([?&](?:access_token|api_?key|key|token|secret|password|sig"
            r"|signature)=)[^&\s#'\"]+"
        ),
        None,
    ),
    (
        re.compile(
            r"(?i)(--?(?:password|passwd|token|secret|api-key|apikey)(?:=|\s+))"
            r"(?:\"[^\"]*\"|'[^']*'|[^\s;&|]+)"
        ),
        None,
    ),
    (
        re.compile(
            # Starts only at a name's first character and never gives the
            # name back, so a long name is scanned once (linear, not quadratic).
            r"(?i)((?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]*?(?:api[_-]?key|secret|token"
            r"|passw(?:or)?d|pwd|credentials?))[A-Za-z0-9_-]++[\"']?\s*+[=:]\s*+)"
            r"(?:\"[^\"]*\"|'[^']*'|[^\s;&|]+)"
        ),
        None,
    ),
)


def redact(text):
    """Remove obvious secrets from display text; best effort, not a guarantee."""
    for pattern, replacement in _SECRETS:
        text = pattern.sub(
            replacement
            if replacement
            else lambda m: (
                m.group(1) + REDACTED + (m.group(2) if m.re.groups > 1 else "")
            ),
            text,
        )
    return text


def _canonical(name, arguments):
    return json.dumps(
        [name, arguments], sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def _bounded_text(text):
    # Redact only a bounded window: the cut keeps PREVIEW_LIMIT characters, and
    # the margin lets a secret that crosses the cut still match and redact.
    redacted = redact(text[: PREVIEW_LIMIT + 2048])
    return redacted[:PREVIEW_LIMIT], len(redacted) > PREVIEW_LIMIT or len(
        text
    ) > PREVIEW_LIMIT + 2048


def builtin_view(name, arguments):
    """Card fields for one built-in call: redacted subject of at most 2,000
    characters. Any argument zeta does not define fails closed (ValueError)."""
    allowed = _BUILTIN_ARGUMENTS.get(name)
    if (
        allowed is None
        or not isinstance(arguments, dict)
        or not set(arguments) <= allowed
        or len(_canonical(name, arguments)) > MAX_BUILTIN_ARGUMENTS
    ):
        raise ValueError("invalid built-in call")
    field = BUILTIN_SUBJECTS[name]
    if name == "bash" and "cmd" in arguments:
        if "command" in arguments:
            raise ValueError("ambiguous command")
        field = "cmd"
    subject, cwd = arguments.get(field), arguments.get("cwd")
    if not isinstance(subject, str) or not subject.strip():
        raise ValueError("missing subject")
    if cwd is not None and not isinstance(cwd, str):
        raise ValueError("invalid cwd")
    text, truncated = _bounded_text(subject)
    view = {
        "action": f"Run {name}",
        "subject": {
            "kind": BUILTIN_SUBJECTS[name],
            "text": text,
            "truncated": truncated,
        },
        "reversible": False,
    }
    if cwd is not None:
        view["cwd"] = _bounded_text(cwd)[0]
    return view


def builtin_digest(name, arguments):
    """Binds a card to the exact call: any changed argument changes it."""
    return hashlib.sha256(_canonical(name, arguments)).hexdigest()


@dataclass(frozen=True)
class BuiltinCall:
    name: str
    digest: str
    preview: dict
    read_after: str = ""


def builtin_call(call):
    """A validated direct built-in call, or ValueError (deny, no card)."""
    name, arguments = call.get("name"), call.get("arguments")
    if call.get("arguments_truncated", False) is not False:
        raise ValueError("arguments not exact")
    view = builtin_view(name, arguments) | {"tool_call_id": call["id"]}
    return BuiltinCall(name, builtin_digest(name, arguments), view)


def builtin_results(rows):
    """Request id -> "done" or "failed": the first result for the call of an
    approval request, among the history rows after that request row."""
    waiting, results = {}, {}
    for row in rows:
        call = row.get("tool_call")
        if (
            row.get("event") == "approval_request"
            and isinstance(row.get("request_id"), str)
            and isinstance(call, dict)
            and isinstance(call.get("id"), str)
        ):
            waiting[call["id"]] = row["request_id"]
            continue
        result = row.get("tool_result")
        if not isinstance(result, dict) or not isinstance(
            result.get("tool_call_id"), str
        ):
            continue
        request = waiting.pop(result["tool_call_id"], None)
        if request is not None:
            failed = result.get("is_error") is not False or result.get("is_canceled")
            results[request] = "failed" if failed else "done"
    return results
