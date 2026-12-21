"""Private correction ledger, proposal/batch read model, and retention (NM-265).

This module is the single owner of improvement SQL, public ids, validation,
secret/size rejection, active-event proof, `(event_id, class_key)` idempotency,
bounded read projections, and retention. Callers (MCP tool adapters, APIs, and
tests) cross this seam rather than writing SQL or duplicating validation rules.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
import sqlite3
import unicodedata
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import uuid4

from nm_core.db import connect, transaction

from . import redaction
from .main_thread import Delivery

_LOG = logging.getLogger("nm_core.agent.improvements")

SOURCES = ("operator_correction", "self_observed")
AREAS = ("memory", "skill", "role", "prompt", "code", "workflow")
SEVERITIES = ("low", "medium", "high", "critical")
CORRECTION_STATES = ("pending", "linked", "resolved", "dismissed")
ACTIVE_CORRECTION_STATES = frozenset({"pending", "linked"})
TERMINAL_CORRECTION_STATES = frozenset({"resolved", "dismissed"})
OPERATOR_CHANNELS = frozenset({"web", "imessage"})
ALLOWED_CHANNELS = frozenset({"web", "imessage", "host", "relay"})
ACTIVE_EVENT_STATES = frozenset({"dispatching", "running"})

TARGET_KINDS = ("memory", "skill", "role", "prompt", "code")
PROPOSAL_STATES = (
    "pending",
    "needs_revision",
    "blocked",
    "blocked_engine_feature",
    "approved",
    "review_ready",
    "applied",
    "failed",
    "rolled_back",
    "dismissed",
)
FILTER_STATES = ("pending", "applied", "failed", "rolled_back", "dismissed")
TERMINAL_PROPOSAL_STATES = frozenset({"applied", "failed", "rolled_back", "dismissed"})
RISKS = ("low", "medium", "high")
PRIVACY_CHECKS = ("passed", "warn", "failed", "unchecked")
BATCH_TRIGGERS = ("scheduled", "on_demand", "urgent")
BATCH_DELIVERY_STATES = ("pending", "sent", "silent", "failed", "skipped")
TRANSITION_ACTORS = ("operator", "agent", "system")
TRANSITION_RESULTS = ("done", "failed", "stale", "unknown", "refused")

MAX_SUMMARY_CHARS = 500
MAX_EXPECTED_CHARS = 500
MAX_CLASS_KEY_CHARS = 64
MAX_LIST_LIMIT = 200
MAX_PAGE_LIMIT = 50
MAX_DOCUMENT_BYTES = 16 * 1024
MAX_DIFF_BYTES = 16 * 1024
MAX_EVIDENCE_ITEMS = 50
MAX_TRANSITION_ITEMS = 50
MAX_BATCH_ITEMS = 20
MAX_LINKED_PROPOSALS = 20
MAX_CHECKS_ITEMS = 20
MAX_CHECK_TEXT_CHARS = 300
MAX_APPROVAL_COMMAND_CHARS = 128
CORRECTION_RETENTION = timedelta(days=365)

CLASS_KEY_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,63}$"
PROPOSAL_ID_PATTERN = r"^IMP-[0-9]{1,18}$"
BATCH_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
_CLASS_KEY_RE = re.compile(CLASS_KEY_PATTERN)
_PROPOSAL_ID_RE = re.compile(PROPOSAL_ID_PATTERN)
_BATCH_ID_RE = re.compile(BATCH_ID_PATTERN)
_OBSERVATION_FIELDS = frozenset(
    {"source", "area", "summary", "expected", "severity", "class_key"}
)

Source = Literal["operator_correction", "self_observed"]
Area = Literal["memory", "skill", "role", "prompt", "code", "workflow"]
Severity = Literal["low", "medium", "high", "critical"]
CorrectionState = Literal["pending", "linked", "resolved", "dismissed"]
TargetKind = Literal["memory", "skill", "role", "prompt", "code"]
ProposalState = Literal[
    "pending",
    "needs_revision",
    "blocked",
    "blocked_engine_feature",
    "approved",
    "review_ready",
    "applied",
    "failed",
    "rolled_back",
    "dismissed",
]

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS improvement_corrections (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        public_id TEXT NOT NULL UNIQUE,
        source TEXT NOT NULL CHECK (source IN ('operator_correction', 'self_observed')),
        event_id TEXT NOT NULL CHECK (length(event_id) > 0),
        channel TEXT NOT NULL CHECK (channel IN ('web', 'imessage', 'host', 'relay')),
        event_at TEXT NOT NULL CHECK (length(event_at) > 0),
        actor TEXT NOT NULL CHECK (actor IN ('operator', 'agent')),
        area TEXT NOT NULL CHECK (area IN ('memory', 'skill', 'role', 'prompt', 'code', 'workflow')),
        severity TEXT NOT NULL CHECK (severity IN ('low', 'medium', 'high', 'critical')),
        class_key TEXT NOT NULL,
        summary TEXT NOT NULL,
        expected TEXT NOT NULL,
        confirmed INTEGER NOT NULL CHECK (confirmed IN (0, 1)),
        state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'linked', 'resolved', 'dismissed')),
        created_at TEXT NOT NULL,
        terminal_at TEXT,
        CHECK (
            (source = 'operator_correction' AND confirmed = 1 AND channel IN ('web', 'imessage') AND actor = 'operator')
            OR (source = 'self_observed' AND confirmed = 0 AND actor = 'agent')
        ),
        CHECK (
            (state IN ('pending', 'linked') AND terminal_at IS NULL)
            OR (state IN ('resolved', 'dismissed') AND terminal_at IS NOT NULL)
        ),
        UNIQUE (event_id, class_key)
    )""",
    """CREATE INDEX IF NOT EXISTS improvement_corrections_state
        ON improvement_corrections(state, created_at, id)""",
    """CREATE INDEX IF NOT EXISTS improvement_corrections_terminal
        ON improvement_corrections(state, terminal_at)
        WHERE terminal_at IS NOT NULL""",
    """CREATE TABLE IF NOT EXISTS improvement_proposals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        public_id TEXT NOT NULL UNIQUE,
        current_revision INTEGER NOT NULL DEFAULT 1 CHECK (current_revision >= 1),
        state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN (
            'pending', 'needs_revision', 'blocked', 'blocked_engine_feature',
            'approved', 'review_ready', 'applied', 'failed', 'rolled_back', 'dismissed'
        )),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        terminal_at TEXT,
        CHECK (
            (state IN (
                'pending', 'needs_revision', 'blocked', 'blocked_engine_feature',
                'approved', 'review_ready'
            ) AND terminal_at IS NULL)
            OR (state IN ('applied', 'failed', 'rolled_back', 'dismissed') AND terminal_at IS NOT NULL)
        )
    )""",
    """CREATE INDEX IF NOT EXISTS improvement_proposals_state
        ON improvement_proposals(state, id DESC)""",
    """CREATE INDEX IF NOT EXISTS improvement_proposals_terminal
        ON improvement_proposals(state, terminal_at)
        WHERE terminal_at IS NOT NULL""",
    f"""CREATE TABLE IF NOT EXISTS improvement_proposal_revisions (
        proposal_id INTEGER NOT NULL REFERENCES improvement_proposals(id) ON DELETE CASCADE,
        revision INTEGER NOT NULL CHECK (revision >= 1),
        target_kind TEXT NOT NULL CHECK (target_kind IN ('memory', 'skill', 'role', 'prompt', 'code')),
        target_name TEXT NOT NULL CHECK (length(target_name) > 0),
        title TEXT NOT NULL CHECK (length(title) > 0),
        rationale TEXT NOT NULL,
        expected_benefit TEXT NOT NULL DEFAULT '',
        before_document TEXT CHECK (
            before_document IS NULL OR length(CAST(before_document AS BLOB)) <= {MAX_DOCUMENT_BYTES}
        ),
        after_document TEXT CHECK (
            after_document IS NULL OR length(CAST(after_document AS BLOB)) <= {MAX_DOCUMENT_BYTES}
        ),
        diff TEXT CHECK (
            diff IS NULL OR length(CAST(diff AS BLOB)) <= {MAX_DIFF_BYTES}
        ),
        base_revision TEXT,
        content_hash TEXT NOT NULL DEFAULT '',
        risk TEXT NOT NULL DEFAULT 'low' CHECK (risk IN ('low', 'medium', 'high')),
        risk_notes TEXT NOT NULL DEFAULT '',
        checks_json TEXT NOT NULL DEFAULT '[]',
        privacy_check TEXT NOT NULL DEFAULT 'passed' CHECK (privacy_check IN ('passed', 'warn', 'failed', 'unchecked')),
        rollback_plan TEXT NOT NULL DEFAULT '',
        approval_command TEXT,
        created_at TEXT NOT NULL,
        PRIMARY KEY (proposal_id, revision)
    )""",
    """CREATE INDEX IF NOT EXISTS improvement_proposal_revisions_target
        ON improvement_proposal_revisions(target_kind, proposal_id DESC, revision DESC)""",
    """CREATE TRIGGER IF NOT EXISTS improvement_proposal_revisions_immutable
        BEFORE UPDATE ON improvement_proposal_revisions
        BEGIN
            SELECT RAISE(ABORT, 'improvement_proposal_revisions rows are immutable');
        END""",
    """CREATE TRIGGER IF NOT EXISTS improvement_proposals_current_revision_exists
        BEFORE UPDATE OF current_revision ON improvement_proposals
        WHEN NOT EXISTS (
            SELECT 1 FROM improvement_proposal_revisions
            WHERE proposal_id = NEW.id AND revision = NEW.current_revision
        )
        BEGIN
            SELECT RAISE(ABORT, 'current_revision must reference an existing proposal revision');
        END""",
    """CREATE TABLE IF NOT EXISTS improvement_proposal_evidence (
        proposal_id INTEGER NOT NULL,
        proposal_revision INTEGER NOT NULL CHECK (proposal_revision >= 1),
        correction_id INTEGER NOT NULL REFERENCES improvement_corrections(id) ON DELETE CASCADE,
        PRIMARY KEY (proposal_id, proposal_revision, correction_id),
        FOREIGN KEY (proposal_id, proposal_revision)
            REFERENCES improvement_proposal_revisions(proposal_id, revision)
            ON DELETE CASCADE
    )""",
    """CREATE INDEX IF NOT EXISTS improvement_proposal_evidence_correction
        ON improvement_proposal_evidence(correction_id)""",
    """CREATE TRIGGER IF NOT EXISTS improvement_proposal_evidence_immutable
        BEFORE UPDATE ON improvement_proposal_evidence
        BEGIN
            SELECT RAISE(ABORT, 'improvement_proposal_evidence rows are immutable');
        END""",
    """CREATE TABLE IF NOT EXISTS improvement_batches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        public_id TEXT NOT NULL UNIQUE,
        slot TEXT NOT NULL UNIQUE,
        trigger_kind TEXT NOT NULL DEFAULT 'scheduled' CHECK (trigger_kind IN ('scheduled', 'on_demand', 'urgent')),
        activity_event_id INTEGER,
        watch_hit_id INTEGER,
        main_event_id TEXT,
        delivery_state TEXT NOT NULL DEFAULT 'pending' CHECK (delivery_state IN ('pending', 'sent', 'silent', 'failed', 'skipped')),
        delivery_message_id TEXT,
        summary TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS improvement_batch_items (
        batch_id INTEGER NOT NULL REFERENCES improvement_batches(id) ON DELETE CASCADE,
        position INTEGER NOT NULL CHECK (position >= 1),
        proposal_id INTEGER NOT NULL,
        proposal_revision INTEGER NOT NULL CHECK (proposal_revision >= 1),
        PRIMARY KEY (batch_id, position),
        UNIQUE (batch_id, proposal_id),
        FOREIGN KEY (proposal_id, proposal_revision)
            REFERENCES improvement_proposal_revisions(proposal_id, revision)
            ON DELETE CASCADE
    )""",
    """CREATE INDEX IF NOT EXISTS improvement_batch_items_proposal
        ON improvement_batch_items(proposal_id, proposal_revision)""",
    """CREATE TABLE IF NOT EXISTS improvement_transitions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        proposal_id INTEGER NOT NULL,
        proposal_revision INTEGER NOT NULL CHECK (proposal_revision >= 1),
        actor TEXT NOT NULL CHECK (actor IN ('operator', 'agent', 'system')),
        operator_event_id TEXT,
        from_state TEXT,
        to_state TEXT NOT NULL,
        target_revision_before TEXT,
        target_revision_after TEXT,
        memory_id TEXT,
        memory_revision TEXT,
        pr_number INTEGER,
        pr_url TEXT,
        pr_head_sha TEXT,
        review_verdict TEXT,
        ci_state TEXT,
        head_changed_after_review INTEGER NOT NULL DEFAULT 0 CHECK (head_changed_after_review IN (0, 1)),
        activation_scope TEXT,
        audit_id TEXT,
        result TEXT NOT NULL DEFAULT 'done' CHECK (result IN ('done', 'failed', 'stale', 'unknown', 'refused')),
        detail TEXT NOT NULL DEFAULT '',
        rollback_of_id INTEGER REFERENCES improvement_transitions(id),
        created_at TEXT NOT NULL,
        FOREIGN KEY (proposal_id, proposal_revision)
            REFERENCES improvement_proposal_revisions(proposal_id, revision)
            ON DELETE CASCADE
    )""",
    """CREATE INDEX IF NOT EXISTS improvement_transitions_proposal
        ON improvement_transitions(proposal_id, id DESC)""",
    """CREATE TRIGGER IF NOT EXISTS improvement_transitions_append_only
        BEFORE UPDATE ON improvement_transitions
        BEGIN
            SELECT RAISE(ABORT, 'improvement_transitions rows are append-only');
        END""",
)


class ImprovementError(Exception):
    """Refusal from the improvement store; messages never echo candidate text."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class ActiveEvent:
    """Host event snapshot. The ledger uses only its event id."""

    event_id: str
    channel: str
    sent_at: str
    actor: str | None = None
    state: str = "running"


@dataclass(frozen=True, slots=True)
class Observation:
    """Candidate correction fields supplied by the model; never raw transcript."""

    source: Source
    area: Area
    summary: str
    expected: str
    severity: Severity
    class_key: str


@dataclass(frozen=True, slots=True)
class Correction:
    """One stored correction ledger row."""

    id: int
    public_id: str
    source: Source
    event_id: str
    channel: str
    event_at: str
    actor: str
    area: Area
    severity: Severity
    class_key: str
    summary: str
    expected: str
    confirmed: bool
    state: CorrectionState
    created_at: str
    terminal_at: str | None

    def receipt(self) -> dict:
        """Compact tool receipt with provenance and no raw or echoed prose."""
        return {
            "id": self.public_id,
            "seq": self.id,
            "source": self.source,
            "confirmed": self.confirmed,
            "state": self.state,
            "event_id": self.event_id,
            "channel": self.channel,
            "event_at": self.event_at,
            "actor": self.actor,
            "area": self.area,
            "severity": self.severity,
            "class_key": self.class_key,
            "created_at": self.created_at,
        }


def _utc_now(at: datetime | None = None) -> str:
    if at is None:
        stamp = datetime.now(UTC)
    else:
        if not isinstance(at, datetime) or at.tzinfo is None:
            raise ImprovementError("invalid_params", "timestamp must be timezone-aware")
        stamp = at.astimezone(UTC)
    return stamp.isoformat(timespec="microseconds")


def _parse_iso_utc(value: str, field: str) -> str:
    if type(value) is not str or not value or len(value) > 64:
        raise ImprovementError("invalid_params", f"{field} must be an ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ImprovementError(
            "invalid_params", f"{field} must be an ISO timestamp"
        ) from None
    if parsed.tzinfo is None:
        raise ImprovementError("invalid_params", f"{field} must include a timezone")
    return parsed.astimezone(UTC).isoformat(timespec="microseconds")


def _has_secret(value: str) -> bool:
    return redaction.redact(value) != value


def _normalize_text(value: object, field: str, limit: int) -> str:
    if type(value) is not str:
        raise ImprovementError("invalid_params", f"{field} must be a string")
    if len(value) > limit:
        raise ImprovementError("field_too_large", f"{field} exceeds {limit} characters")
    raw = value.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = "".join(ch for ch in raw if unicodedata.category(ch) != "Cf").strip()
    if not cleaned:
        raise ImprovementError("invalid_params", f"{field} must not be blank")
    if len(cleaned) > limit:
        raise ImprovementError("field_too_large", f"{field} exceeds {limit} characters")
    for ch in cleaned:
        if ch not in ("\n", "\t") and (
            ord(ch) < 32 or ord(ch) == 127 or unicodedata.category(ch) == "Cc"
        ):
            raise ImprovementError(
                "invalid_params", f"{field} contains unsupported control characters"
            )
    if _has_secret(raw) or _has_secret(cleaned):
        raise ImprovementError(
            "secret_detected", f"{field} holds a secret-like or sensitive value"
        )
    return cleaned


def _validate_class_key(value: object) -> str:
    if type(value) is not str:
        raise ImprovementError("invalid_params", "class_key must be a string")
    if len(value) > MAX_CLASS_KEY_CHARS:
        raise ImprovementError(
            "field_too_large", f"class_key exceeds {MAX_CLASS_KEY_CHARS} characters"
        )
    if not _CLASS_KEY_RE.fullmatch(value):
        raise ImprovementError(
            "invalid_params",
            "class_key must be lowercase ASCII letters, digits, dots, underscores, or hyphens",
        )
    if _has_secret(value):
        raise ImprovementError(
            "secret_detected", "class_key holds a secret-like or sensitive value"
        )
    return value


def _validate_observation(
    observation: Observation | Mapping[str, object],
) -> Observation:
    if isinstance(observation, Observation):
        raw = {
            "source": observation.source,
            "area": observation.area,
            "summary": observation.summary,
            "expected": observation.expected,
            "severity": observation.severity,
            "class_key": observation.class_key,
        }
    elif isinstance(observation, Mapping):
        if set(observation.keys()) != _OBSERVATION_FIELDS:
            raise ImprovementError(
                "invalid_params", "observation fields do not match the allowed schema"
            )
        raw = observation
    else:
        raise ImprovementError("invalid_params", "observation must be a mapping")

    source = raw["source"]
    area = raw["area"]
    severity = raw["severity"]
    if type(source) is not str or source not in SOURCES:
        raise ImprovementError("invalid_params", "unsupported correction source")
    if type(area) is not str or area not in AREAS:
        raise ImprovementError("invalid_params", "unsupported correction area")
    if type(severity) is not str or severity not in SEVERITIES:
        raise ImprovementError("invalid_params", "unsupported correction severity")

    summary = _normalize_text(raw["summary"], "summary", MAX_SUMMARY_CHARS)
    expected = _normalize_text(raw["expected"], "expected", MAX_EXPECTED_CHARS)
    class_key = _validate_class_key(raw["class_key"])
    return Observation(
        source=source,
        area=area,
        summary=summary,
        expected=expected,
        severity=severity,
        class_key=class_key,
    )


def _event_id(active_event: ActiveEvent | Delivery | None) -> str:
    if active_event is None:
        raise ImprovementError(
            "no_active_event", "recording a correction requires an active event"
        )
    if isinstance(active_event, ActiveEvent):
        event_id = active_event.event_id
    elif isinstance(active_event, Delivery):
        event_id = active_event.id
    else:
        raise ImprovementError("invalid_params", "invalid active event")
    if type(event_id) is not str or not 1 <= len(event_id) <= 128:
        raise ImprovementError("invalid_params", "invalid active event id")
    return event_id


def _ensure_schema(db) -> None:
    for statement in _SCHEMA:
        db.execute(statement)


def _table_exists(db, name: str = "improvement_corrections") -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _row_to_correction(row) -> Correction:
    return Correction(
        id=row["id"],
        public_id=row["public_id"],
        source=row["source"],
        event_id=row["event_id"],
        channel=row["channel"],
        event_at=row["event_at"],
        actor=row["actor"],
        area=row["area"],
        severity=row["severity"],
        class_key=row["class_key"],
        summary=row["summary"],
        expected=row["expected"],
        confirmed=bool(row["confirmed"]),
        state=row["state"],
        created_at=row["created_at"],
        terminal_at=row["terminal_at"],
    )


def _parse_utc_dt(value: object) -> datetime | None:
    if type(value) is not str or not value or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _delete_ids(db, table: str, ids: list[int]) -> int:
    deleted = 0
    for start in range(0, len(ids), 400):
        chunk = ids[start : start + 400]
        marks = ",".join("?" for _ in chunk)
        deleted += db.execute(
            f"DELETE FROM {table} WHERE id IN ({marks})", chunk
        ).rowcount
    return deleted


def _prune_db(db, *, at: datetime | None = None) -> int:
    if at is not None and (not isinstance(at, datetime) or at.tzinfo is None):
        raise ImprovementError("invalid_params", "timestamp must be timezone-aware")
    now_utc = datetime.now(UTC) if at is None else at.astimezone(UTC)
    cutoff_dt = now_utc - CORRECTION_RETENTION

    candidates = db.execute(
        """SELECT id, terminal_at
           FROM improvement_corrections
           WHERE state IN ('resolved', 'dismissed')
             AND terminal_at IS NOT NULL"""
    ).fetchall()

    linked_proposals: dict[int, list[tuple[str, str | None]]] = {}
    if (
        candidates
        and _table_exists(db, "improvement_proposal_evidence")
        and _table_exists(db, "improvement_proposals")
    ):
        cand_ids = [row["id"] for row in candidates]
        for start in range(0, len(cand_ids), 400):
            chunk = cand_ids[start : start + 400]
            marks = ",".join("?" for _ in chunk)
            for link in db.execute(
                f"""SELECT DISTINCT e.correction_id, p.id AS pid, p.state, p.terminal_at
                    FROM improvement_proposal_evidence e
                    JOIN improvement_proposals p ON p.id = e.proposal_id
                    WHERE e.correction_id IN ({marks})""",
                chunk,
            ).fetchall():
                linked_proposals.setdefault(link["correction_id"], []).append(
                    (link["state"], link["terminal_at"])
                )

    expired_corrections: list[int] = []
    for row in candidates:
        corr_terminal = _parse_utc_dt(row["terminal_at"])
        if corr_terminal is None:
            continue
        effective_terminal = corr_terminal
        keep = False
        for prop_state, prop_terminal_raw in linked_proposals.get(row["id"], ()):
            if prop_state not in TERMINAL_PROPOSAL_STATES:
                keep = True
                break
            prop_terminal = _parse_utc_dt(prop_terminal_raw)
            if prop_terminal is None:
                keep = True
                break
            effective_terminal = max(effective_terminal, prop_terminal)
        if not keep and effective_terminal < cutoff_dt:
            expired_corrections.append(row["id"])

    pruned = (
        _delete_ids(db, "improvement_corrections", expired_corrections)
        if expired_corrections
        else 0
    )

    if _table_exists(db, "improvement_batches"):
        expired_batches = [
            row["id"]
            for row in db.execute(
                "SELECT id, created_at FROM improvement_batches"
            ).fetchall()
            if (created_dt := _parse_utc_dt(row["created_at"])) is not None
            and created_dt < cutoff_dt
        ]
        if expired_batches:
            _delete_ids(db, "improvement_batches", expired_batches)
    return pruned


def initialize(*, at: datetime | None = None) -> int:
    """Create the improvement ledger tables and prune eligible terminal history."""
    if at is not None and (not isinstance(at, datetime) or at.tzinfo is None):
        raise ImprovementError("invalid_params", "timestamp must be timezone-aware")
    with closing(connect("agent")) as db, transaction(db, write=True):
        _ensure_schema(db)
        pruned = _prune_db(db, at=at)
    if pruned:
        _LOG.info("pruned %d improvement corrections", pruned)
    return pruned


def prune(*, at: datetime | None = None) -> int:
    """Delete terminal corrections older than CORRECTION_RETENTION.

    Pending and linked/active evidence is never pruned, regardless of age.
    """
    if at is not None and (not isinstance(at, datetime) or at.tzinfo is None):
        raise ImprovementError("invalid_params", "timestamp must be timezone-aware")
    with closing(connect("agent")) as db, transaction(db, write=True):
        _ensure_schema(db)
        pruned = _prune_db(db, at=at)
    if pruned:
        _LOG.info("pruned %d improvement corrections", pruned)
    return pruned


def record(
    observation: Observation | Mapping[str, object],
    active_event: ActiveEvent | Delivery | None = None,
    *,
    at: datetime | None = None,
) -> Correction:
    """Validate and record one correction observation.

    - Every correction requires an active event so `(event_id, class_key)`
      idempotency holds unconditionally. The write transaction verifies the
      event id and takes state, channel, and time from main_thread_events.
    - Explicit operator corrections require an active web or iMessage event and
      are stored as confirmed with `actor="operator"`.
    - Self-observed records are allowed in any active turn (including web,
      iMessage, host, and relay turns) and are always unconfirmed with `actor="agent"`.
    - `(event_id, class_key)` is idempotent and returns the existing record.
    - Secret-like or oversized inputs raise `ImprovementError` and write nothing.
    """
    clean = _validate_observation(observation)
    event_id = _event_id(active_event)
    created_at = _utc_now(at)

    with closing(connect("agent")) as db, transaction(db, write=True):
        _ensure_schema(db)
        try:
            row = db.execute(
                "SELECT channel, sent_at, state FROM main_thread_events WHERE id=?",
                (event_id,),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            # A ledger initialized before the main thread has no active events.
            if str(exc) != "no such table: main_thread_events":
                raise
            row = None
        if row is None or row["state"] not in ACTIVE_EVENT_STATES:
            raise ImprovementError(
                "no_active_event", "active event is no longer running"
            )
        channel = row["channel"]
        confirmed = clean.source == "operator_correction"
        if confirmed and channel not in OPERATOR_CHANNELS:
            raise ImprovementError(
                "not_operator_event",
                "only an active web or iMessage event can record an operator correction",
            )
        if channel not in ALLOWED_CHANNELS:
            raise ImprovementError("invalid_params", "unsupported active event channel")
        event_at = _parse_iso_utc(row["sent_at"], "event_at")
        actor = "operator" if confirmed else "agent"

        existing = db.execute(
            """SELECT * FROM improvement_corrections
            WHERE event_id=? AND class_key=?""",
            (event_id, clean.class_key),
        ).fetchone()
        if existing is not None:
            return _row_to_correction(existing)

        placeholder = f"tmp-{uuid4().hex}"
        cursor = db.execute(
            """INSERT INTO improvement_corrections (
                public_id, source, event_id, channel, event_at, actor,
                area, severity, class_key, summary, expected,
                confirmed, state, created_at, terminal_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, NULL)""",
            (
                placeholder,
                clean.source,
                event_id,
                channel,
                event_at,
                actor,
                clean.area,
                clean.severity,
                clean.class_key,
                clean.summary,
                clean.expected,
                1 if confirmed else 0,
                created_at,
            ),
        )
        row_id = cursor.lastrowid
        public_id = f"COR-{row_id:03d}"
        db.execute(
            "UPDATE improvement_corrections SET public_id=? WHERE id=?",
            (public_id, row_id),
        )
        stored = db.execute(
            "SELECT * FROM improvement_corrections WHERE id=?", (row_id,)
        ).fetchone()
        return _row_to_correction(stored)


def get_correction(identifier: str | int) -> Correction | None:
    """Read one correction by public id (`COR-001`) or numeric row id."""
    if type(identifier) is int:
        if identifier < 1:
            return None
        query, param = "SELECT * FROM improvement_corrections WHERE id=?", identifier
    elif type(identifier) is str and identifier:
        query, param = (
            "SELECT * FROM improvement_corrections WHERE public_id=?",
            identifier,
        )
    else:
        return None
    with closing(connect("agent")) as db, transaction(db):
        if not _table_exists(db):
            return None
        row = db.execute(query, (param,)).fetchone()
        return _row_to_correction(row) if row is not None else None


def list_corrections(
    *,
    state: CorrectionState | None = None,
    source: Source | None = None,
    area: Area | None = None,
    limit: int = 50,
    before: int | None = None,
) -> list[Correction]:
    """List corrections newest first with optional filters and cursor."""
    clauses = []
    params: list[object] = []
    for col, value, allowed in (
        ("state", state, CORRECTION_STATES),
        ("source", source, SOURCES),
        ("area", area, AREAS),
    ):
        if value is None:
            continue
        if value not in allowed:
            raise ImprovementError("invalid_params", f"unsupported correction {col}")
        clauses.append(f"{col}=?")
        params.append(value)
    if type(limit) is not int or not 1 <= limit <= MAX_LIST_LIMIT:
        raise ImprovementError(
            "invalid_params", f"limit must be between 1 and {MAX_LIST_LIMIT}"
        )
    if before is not None:
        if type(before) is not int or before < 1:
            raise ImprovementError("invalid_params", "invalid cursor")
        clauses.append("id<?")
        params.append(before)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)

    with closing(connect("agent")) as db, transaction(db):
        if not _table_exists(db):
            return []
        rows = db.execute(
            f"SELECT * FROM improvement_corrections {where} ORDER BY id DESC LIMIT ?",
            params,
        ).fetchall()
        return [_row_to_correction(row) for row in rows]


def transition_correction(
    public_id: str,
    state: CorrectionState,
    *,
    at: datetime | None = None,
) -> Correction:
    """Move a correction to `pending`, `linked`, `resolved`, or `dismissed`."""
    if type(public_id) is not str or not public_id:
        raise ImprovementError("invalid_params", "invalid correction id")
    if type(state) is not str or state not in CORRECTION_STATES:
        raise ImprovementError("invalid_params", "unsupported correction state")
    terminal_at = _utc_now(at) if state in TERMINAL_CORRECTION_STATES else None
    with closing(connect("agent")) as db, transaction(db, write=True):
        _ensure_schema(db)
        row = db.execute(
            "SELECT * FROM improvement_corrections WHERE public_id=?", (public_id,)
        ).fetchone()
        if row is None:
            raise ImprovementError("not_found", "correction not found")
        db.execute(
            """UPDATE improvement_corrections
            SET state=?, terminal_at=?
            WHERE public_id=?""",
            (state, terminal_at, public_id),
        )
        updated = db.execute(
            "SELECT * FROM improvement_corrections WHERE public_id=?", (public_id,)
        ).fetchone()
        return _row_to_correction(updated)


def _check_utf8_bytes(value: object, field: str, max_bytes: int) -> str | None:
    if value is None:
        return None
    if type(value) is not str:
        raise ImprovementError("invalid_params", f"{field} must be a string")
    # Every UTF-8 character encodes to >= 1 byte, so reject huge strings in O(1).
    if len(value) > max_bytes or len(value.encode("utf-8")) > max_bytes:
        raise ImprovementError(
            "field_too_large", f"{field} exceeds {max_bytes} UTF-8 bytes"
        )
    return value


def validate_revision_documents(
    *,
    before_document: str | None = None,
    after_document: str | None = None,
    diff: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Validate bounded UTF-8 byte limits and secret absence for revision documents."""
    before = _check_utf8_bytes(before_document, "before_document", MAX_DOCUMENT_BYTES)
    after = _check_utf8_bytes(after_document, "after_document", MAX_DOCUMENT_BYTES)
    stored_diff = _check_utf8_bytes(diff, "diff", MAX_DIFF_BYTES)
    for field, text in (
        ("before_document", before),
        ("after_document", after),
        ("diff", stored_diff),
    ):
        if text is not None and _has_secret(text):
            raise ImprovementError(
                "secret_detected", f"{field} holds a secret-like or sensitive value"
            )
    return before, after, stored_diff


def _truncate_utf8(value: str | None, max_bytes: int) -> tuple[str | None, bool]:
    if value is None:
        return None, False
    raw = value.encode("utf-8")
    if len(raw) <= max_bytes:
        return value, False
    end = max_bytes
    while end > 0 and (raw[end] & 0xC0) == 0x80:
        end -= 1
    return raw[:end].decode("utf-8"), True


def _safe_approval_command(value: str | None) -> str | None:
    """Pass through a server-stored inert exact command; never synthesize one."""
    if type(value) is not str:
        return None
    cleaned = "".join(ch for ch in value if unicodedata.category(ch) != "Cf").strip()
    if not cleaned or len(cleaned) > MAX_APPROVAL_COMMAND_CHARS:
        return None
    for ch in cleaned:
        if ord(ch) < 32 or ord(ch) == 127 or unicodedata.category(ch) == "Cc":
            return None
    if _has_secret(value) or _has_secret(cleaned):
        return None
    return cleaned


def _parse_checks(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    items: list[str] = []
    for entry in parsed[:MAX_CHECKS_ITEMS]:
        if isinstance(entry, str):
            text = entry.strip()
        elif isinstance(entry, dict) and isinstance(entry.get("name"), str):
            parts = [entry["name"].strip()]
            status = entry.get("status")
            detail = entry.get("detail")
            if isinstance(status, str) and status.strip():
                parts.append(f"[{status.strip()}]")
            if isinstance(detail, str) and detail.strip():
                parts.append(f"— {detail.strip()}")
            text = " ".join(p for p in parts if p)
        else:
            continue
        if text:
            items.append(text[:MAX_CHECK_TEXT_CHARS])
    return items


def _compute_diff(
    stored_diff: str | None,
    before: str | None,
    after: str | None,
    target_name: str,
) -> tuple[str | None, bool]:
    """Return `(diff_text, truncated)` with strict pre-diff byte bounds and streaming cap."""
    _check_utf8_bytes(stored_diff, "diff", MAX_DIFF_BYTES)
    _check_utf8_bytes(before, "before_document", MAX_DOCUMENT_BYTES)
    _check_utf8_bytes(after, "after_document", MAX_DOCUMENT_BYTES)
    if stored_diff is not None and stored_diff != "":
        return stored_diff, False
    if before is None or after is None:
        return stored_diff, False
    chunks: list[str] = []
    used = 0
    truncated = False
    for line in difflib.unified_diff(
        before.splitlines(),
        after.splitlines(),
        fromfile=f"a/{target_name}",
        tofile=f"b/{target_name}",
        lineterm="",
    ):
        piece = line if not chunks else "\n" + line
        piece_bytes = len(piece.encode("utf-8"))
        if used + piece_bytes > MAX_DIFF_BYTES:
            remaining = MAX_DIFF_BYTES - used
            if remaining > 0:
                prefix, _ = _truncate_utf8(piece, remaining)
                if prefix:
                    chunks.append(prefix)
            truncated = True
            break
        chunks.append(piece)
        used += piece_bytes
    return ("".join(chunks) if chunks else ""), truncated


def _validate_page_args(limit: int, before: int | None) -> None:
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE_LIMIT:
        raise ImprovementError(
            "invalid_params", f"limit must be between 1 and {MAX_PAGE_LIMIT}"
        )
    if before is not None and (type(before) is not int or before < 1):
        raise ImprovementError("invalid_params", "invalid cursor")


def _correction_view(
    row, *, linked_proposals: list[str] | None = None
) -> dict[str, object]:
    return {
        "id": row["public_id"],
        "seq": row["id"],
        "source": row["source"],
        "confirmed": bool(row["confirmed"]),
        "event_id": row["event_id"],
        "channel": row["channel"],
        "event_at": row["event_at"],
        "actor": row["actor"],
        "area": row["area"],
        "severity": row["severity"],
        "class_key": row["class_key"],
        "summary": row["summary"],
        "expected": row["expected"],
        "state": row["state"],
        "linked_proposals": list(linked_proposals or ()),
        "created_at": row["created_at"],
        "terminal_at": row["terminal_at"],
    }


def _transition_view(row) -> dict[str, object]:
    return {
        "id": row["id"],
        "proposal_revision": row["proposal_revision"],
        "actor": row["actor"],
        "operator_event_id": row["operator_event_id"],
        "from_state": row["from_state"],
        "to_state": row["to_state"],
        "target_revision_before": row["target_revision_before"],
        "target_revision_after": row["target_revision_after"],
        "memory_id": row["memory_id"],
        "memory_revision": row["memory_revision"],
        "pr_number": row["pr_number"],
        "pr_url": row["pr_url"],
        "pr_head_sha": row["pr_head_sha"],
        "review_verdict": row["review_verdict"],
        "ci_state": row["ci_state"],
        "head_changed_after_review": bool(row["head_changed_after_review"]),
        "activation_scope": row["activation_scope"],
        "audit_id": row["audit_id"],
        "result": row["result"],
        "detail": row["detail"],
        "rollback_of_id": row["rollback_of_id"],
        "created_at": row["created_at"],
    }


def _derive_pr_facts(transitions: list[dict[str, object]]) -> dict[str, object] | None:
    number = None
    url = None
    head_sha = None
    review_verdict = None
    ci_state = None
    head_changed = False
    for row in transitions:
        if row["pr_number"] is not None:
            number = row["pr_number"]
        if row["pr_url"]:
            url = row["pr_url"]
        if row["pr_head_sha"]:
            head_sha = row["pr_head_sha"]
        if row["review_verdict"]:
            review_verdict = row["review_verdict"]
        if row["ci_state"]:
            ci_state = row["ci_state"]
        if row["head_changed_after_review"]:
            head_changed = True
        elif row["review_verdict"] in ("pass", "fail") and row["pr_head_sha"]:
            head_changed = False
    if (
        number is None
        and not url
        and not head_sha
        and not review_verdict
        and not ci_state
    ):
        return None
    return {
        "number": number,
        "url": url,
        "head_sha": head_sha,
        "review_verdict": review_verdict,
        "ci_state": ci_state,
        "head_changed_after_review": head_changed,
    }


def _derive_memory_facts(
    transitions: list[dict[str, object]],
) -> dict[str, object] | None:
    entry_id = None
    revision = None
    for row in transitions:
        if row["memory_id"]:
            entry_id = row["memory_id"]
            revision = row["memory_revision"]
    if not entry_id:
        return None
    return {"entry_id": entry_id, "revision": revision}


def _empty_counts() -> dict[str, int]:
    return {"all": 0, **{state: 0 for state in FILTER_STATES}}


def _batch_items(db, batch_id: int) -> list[dict[str, object]]:
    if not (
        _table_exists(db, "improvement_batch_items")
        and _table_exists(db, "improvement_proposals")
        and _table_exists(db, "improvement_proposal_revisions")
    ):
        return []
    rows = db.execute(
        """SELECT
               bi.position,
               bi.proposal_revision,
               p.public_id,
               p.state,
               r.title,
               r.target_kind,
               r.target_name,
               r.risk,
               r.approval_command
           FROM improvement_batch_items bi
           JOIN improvement_proposals p ON p.id = bi.proposal_id
           JOIN improvement_proposal_revisions r
             ON r.proposal_id = bi.proposal_id AND r.revision = bi.proposal_revision
           WHERE bi.batch_id = ?
           ORDER BY bi.position ASC
           LIMIT ?""",
        (batch_id, MAX_BATCH_ITEMS),
    ).fetchall()
    return [
        {
            "position": row["position"],
            "proposal_id": row["public_id"],
            "proposal_revision": row["proposal_revision"],
            "title": row["title"],
            "target_kind": row["target_kind"],
            "target_name": row["target_name"],
            "state": row["state"],
            "risk": row["risk"],
            "approval_command": _safe_approval_command(row["approval_command"]),
        }
        for row in rows
    ]


def _batch_view(db, row) -> dict[str, object]:
    return {
        "id": row["public_id"],
        "seq": row["id"],
        "slot": row["slot"],
        "trigger_kind": row["trigger_kind"],
        "activity_event_id": row["activity_event_id"],
        "watch_hit_id": row["watch_hit_id"],
        "main_event_id": row["main_event_id"],
        "delivery_state": row["delivery_state"],
        "delivery_message_id": row["delivery_message_id"],
        "summary": row["summary"],
        "created_at": row["created_at"],
        "items": _batch_items(db, row["id"]),
    }


def list_corrections_page(
    *,
    state: CorrectionState | None = None,
    source: Source | None = None,
    area: Area | None = None,
    limit: int = 20,
    before: int | None = None,
) -> dict[str, object]:
    """Bounded, newest-first correction page with linked proposal public ids."""
    clauses: list[str] = []
    params: list[object] = []
    for col, value, allowed in (
        ("state", state, CORRECTION_STATES),
        ("source", source, SOURCES),
        ("area", area, AREAS),
    ):
        if value is None:
            continue
        if type(value) is not str or value not in allowed:
            raise ImprovementError("invalid_params", f"unsupported correction {col}")
        clauses.append(f"{col}=?")
        params.append(value)
    _validate_page_args(limit, before)
    if before is not None:
        clauses.append("id<?")
        params.append(before)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit + 1)

    with closing(connect("agent")) as db, transaction(db):
        if not _table_exists(db, "improvement_corrections"):
            return {"corrections": [], "next_before": None}
        rows = db.execute(
            f"SELECT * FROM improvement_corrections {where} ORDER BY id DESC LIMIT ?",
            params,
        ).fetchall()
        has_more = len(rows) > limit
        page = rows[:limit]
        linked: dict[int, list[str]] = {}
        if (
            page
            and _table_exists(db, "improvement_proposal_evidence")
            and _table_exists(db, "improvement_proposals")
        ):
            ids = [row["id"] for row in page]
            marks = ",".join("?" for _ in ids)
            links = db.execute(
                f"""SELECT DISTINCT e.correction_id, p.public_id, p.id AS pid
                    FROM improvement_proposal_evidence e
                    JOIN improvement_proposals p ON p.id = e.proposal_id
                    WHERE e.correction_id IN ({marks})
                    ORDER BY p.id DESC""",
                ids,
            ).fetchall()
            for link in links:
                bucket = linked.setdefault(link["correction_id"], [])
                if (
                    len(bucket) < MAX_LINKED_PROPOSALS
                    and link["public_id"] not in bucket
                ):
                    bucket.append(link["public_id"])
        return {
            "corrections": [
                _correction_view(row, linked_proposals=linked.get(row["id"]))
                for row in page
            ],
            "next_before": page[-1]["id"] if has_more and page else None,
        }


def list_proposals(
    *,
    state: ProposalState | None = None,
    target_kind: TargetKind | None = None,
    limit: int = 20,
    before: int | None = None,
) -> dict[str, object]:
    """Bounded, newest-first proposal list reading each proposal's current revision."""
    if state is not None and (type(state) is not str or state not in PROPOSAL_STATES):
        raise ImprovementError("invalid_params", "unsupported proposal state")
    if target_kind is not None and (
        type(target_kind) is not str or target_kind not in TARGET_KINDS
    ):
        raise ImprovementError("invalid_params", "unsupported proposal target_kind")
    _validate_page_args(limit, before)

    clauses: list[str] = []
    params: list[object] = []
    if state is not None:
        clauses.append("p.state=?")
        params.append(state)
    if target_kind is not None:
        clauses.append("r.target_kind=?")
        params.append(target_kind)
    if before is not None:
        clauses.append("p.id<?")
        params.append(before)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit + 1)

    with closing(connect("agent")) as db, transaction(db):
        if not (
            _table_exists(db, "improvement_proposals")
            and _table_exists(db, "improvement_proposal_revisions")
        ):
            return {
                "proposals": [],
                "counts": _empty_counts(),
                "next_before": None,
            }
        counts = _empty_counts()
        count_where = "WHERE r.target_kind=?" if target_kind is not None else ""
        count_params = (target_kind,) if target_kind is not None else ()
        for row in db.execute(
            f"""SELECT p.state, COUNT(*) AS n
                FROM improvement_proposals p
                JOIN improvement_proposal_revisions r
                  ON r.proposal_id = p.id AND r.revision = p.current_revision
                {count_where}
                GROUP BY p.state""",
            count_params,
        ).fetchall():
            counts["all"] += row["n"]
            if row["state"] in counts:
                counts[row["state"]] = row["n"]

        rows = db.execute(
            f"""SELECT
                    p.id, p.public_id, p.current_revision AS revision, p.state,
                    p.created_at, p.updated_at,
                    r.target_kind, r.target_name, r.title, r.rationale,
                    r.risk, r.privacy_check, r.approval_command
                FROM improvement_proposals p
                JOIN improvement_proposal_revisions r
                  ON r.proposal_id = p.id AND r.revision = p.current_revision
                {where}
                ORDER BY p.id DESC
                LIMIT ?""",
            params,
        ).fetchall()
        has_more = len(rows) > limit
        page = rows[:limit]
        evidence_counts: dict[tuple[int, int], int] = {}
        batch_ids: dict[int, str] = {}
        if page:
            ids = [row["id"] for row in page]
            marks = ",".join("?" for _ in ids)
            if _table_exists(db, "improvement_proposal_evidence"):
                for ev in db.execute(
                    f"""SELECT proposal_id, proposal_revision, COUNT(*) AS n
                        FROM improvement_proposal_evidence
                        WHERE proposal_id IN ({marks})
                        GROUP BY proposal_id, proposal_revision""",
                    ids,
                ).fetchall():
                    evidence_counts[(ev["proposal_id"], ev["proposal_revision"])] = ev[
                        "n"
                    ]
            if _table_exists(db, "improvement_batch_items") and _table_exists(
                db, "improvement_batches"
            ):
                for batch in db.execute(
                    f"""SELECT bi.proposal_id, b.public_id
                        FROM improvement_batch_items bi
                        JOIN improvement_batches b ON b.id = bi.batch_id
                        WHERE bi.proposal_id IN ({marks})
                        ORDER BY b.id DESC""",
                    ids,
                ).fetchall():
                    batch_ids.setdefault(batch["proposal_id"], batch["public_id"])

        return {
            "proposals": [
                {
                    "id": row["public_id"],
                    "seq": row["id"],
                    "revision": row["revision"],
                    "state": row["state"],
                    "target_kind": row["target_kind"],
                    "target_name": row["target_name"],
                    "title": row["title"],
                    "rationale": row["rationale"],
                    "risk": row["risk"],
                    "privacy_check": row["privacy_check"],
                    "evidence_count": evidence_counts.get(
                        (row["id"], row["revision"]), 0
                    ),
                    "approval_command": _safe_approval_command(row["approval_command"]),
                    "batch_id": batch_ids.get(row["id"]),
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
                for row in page
            ],
            "counts": counts,
            "next_before": page[-1]["id"] if has_more and page else None,
        }


def get_proposal(
    public_id: str,
    *,
    revision: int | None = None,
    transitions_before: int | None = None,
) -> dict[str, object] | None:
    """Read one proposal (current revision by default, or an exact immutable revision).

    Returns bounded documents/diff, revision-bound evidence, latest batch ref,
    newest bounded transitions ordered chronologically with continuation metadata,
    and PR/memory facts derived from the newest transition window.
    """
    if type(public_id) is not str or not _PROPOSAL_ID_RE.fullmatch(public_id):
        raise ImprovementError("invalid_params", "invalid proposal id")
    if revision is not None and (type(revision) is not int or revision < 1):
        raise ImprovementError("invalid_params", "invalid proposal revision")
    if transitions_before is not None and (
        type(transitions_before) is not int or transitions_before < 1
    ):
        raise ImprovementError("invalid_params", "invalid transitions cursor")

    with closing(connect("agent")) as db, transaction(db):
        if not (
            _table_exists(db, "improvement_proposals")
            and _table_exists(db, "improvement_proposal_revisions")
        ):
            return None
        row = db.execute(
            "SELECT * FROM improvement_proposals WHERE public_id=?", (public_id,)
        ).fetchone()
        if row is None:
            return None

        target_revision = row["current_revision"] if revision is None else revision
        rev_row = db.execute(
            """SELECT
                   proposal_id, revision, target_kind, target_name, title,
                   rationale, expected_benefit,
                   length(CAST(before_document AS BLOB)) AS before_bytes,
                   CASE
                       WHEN before_document IS NOT NULL
                            AND length(CAST(before_document AS BLOB)) > ?
                       THEN NULL
                       ELSE before_document
                   END AS before_document,
                   length(CAST(after_document AS BLOB)) AS after_bytes,
                   CASE
                       WHEN after_document IS NOT NULL
                            AND length(CAST(after_document AS BLOB)) > ?
                       THEN NULL
                       ELSE after_document
                   END AS after_document,
                   length(CAST(diff AS BLOB)) AS diff_bytes,
                   CASE
                       WHEN diff IS NOT NULL
                            AND length(CAST(diff AS BLOB)) > ?
                       THEN NULL
                       ELSE diff
                   END AS diff,
                   base_revision, content_hash, risk, risk_notes,
                   checks_json, privacy_check, rollback_plan, approval_command,
                   created_at
               FROM improvement_proposal_revisions
               WHERE proposal_id = ? AND revision = ?""",
            (
                MAX_DOCUMENT_BYTES,
                MAX_DOCUMENT_BYTES,
                MAX_DIFF_BYTES,
                row["id"],
                target_revision,
            ),
        ).fetchone()
        if rev_row is None:
            return None

        if (
            rev_row["before_bytes"] is not None
            and rev_row["before_bytes"] > MAX_DOCUMENT_BYTES
        ):
            raise ImprovementError(
                "field_too_large",
                f"before_document exceeds {MAX_DOCUMENT_BYTES} UTF-8 bytes",
            )
        if (
            rev_row["after_bytes"] is not None
            and rev_row["after_bytes"] > MAX_DOCUMENT_BYTES
        ):
            raise ImprovementError(
                "field_too_large",
                f"after_document exceeds {MAX_DOCUMENT_BYTES} UTF-8 bytes",
            )
        if rev_row["diff_bytes"] is not None and rev_row["diff_bytes"] > MAX_DIFF_BYTES:
            raise ImprovementError(
                "field_too_large",
                f"diff exceeds {MAX_DIFF_BYTES} UTF-8 bytes",
            )

        before_doc = rev_row["before_document"]
        after_doc = rev_row["after_document"]
        diff_text, diff_truncated = _compute_diff(
            rev_row["diff"],
            before_doc,
            after_doc,
            rev_row["target_name"],
        )

        evidence: list[dict[str, object]] = []
        evidence_truncated = False
        if _table_exists(db, "improvement_proposal_evidence") and _table_exists(
            db, "improvement_corrections"
        ):
            ev_rows = db.execute(
                """SELECT c.*
                   FROM improvement_proposal_evidence e
                   JOIN improvement_corrections c ON c.id = e.correction_id
                   WHERE e.proposal_id = ? AND e.proposal_revision = ?
                   ORDER BY c.id DESC
                   LIMIT ?""",
                (row["id"], target_revision, MAX_EVIDENCE_ITEMS + 1),
            ).fetchall()
            evidence_truncated = len(ev_rows) > MAX_EVIDENCE_ITEMS
            evidence = [
                _correction_view(ev, linked_proposals=[row["public_id"]])
                for ev in ev_rows[:MAX_EVIDENCE_ITEMS]
            ]

        batch_summary: dict[str, object] | None = None
        if _table_exists(db, "improvement_batch_items") and _table_exists(
            db, "improvement_batches"
        ):
            batch_row = db.execute(
                """SELECT b.*, bi.proposal_revision
                   FROM improvement_batch_items bi
                   JOIN improvement_batches b ON b.id = bi.batch_id
                   WHERE bi.proposal_id = ?
                   ORDER BY b.id DESC
                   LIMIT 1""",
                (row["id"],),
            ).fetchone()
            if batch_row is not None:
                batch_summary = {
                    "id": batch_row["public_id"],
                    "seq": batch_row["id"],
                    "slot": batch_row["slot"],
                    "trigger_kind": batch_row["trigger_kind"],
                    "activity_event_id": batch_row["activity_event_id"],
                    "watch_hit_id": batch_row["watch_hit_id"],
                    "main_event_id": batch_row["main_event_id"],
                    "delivery_state": batch_row["delivery_state"],
                    "proposal_revision": batch_row["proposal_revision"],
                    "created_at": batch_row["created_at"],
                }

        transitions: list[dict[str, object]] = []
        transitions_truncated = False
        transitions_next_before: int | None = None
        facts_window: list[dict[str, object]] = []
        if _table_exists(db, "improvement_transitions"):
            if transitions_before is None:
                tr_rows = db.execute(
                    """SELECT *
                       FROM improvement_transitions
                       WHERE proposal_id = ?
                       ORDER BY id DESC
                       LIMIT ?""",
                    (row["id"], MAX_TRANSITION_ITEMS + 1),
                ).fetchall()
                transitions_truncated = len(tr_rows) > MAX_TRANSITION_ITEMS
                window = list(reversed(tr_rows[:MAX_TRANSITION_ITEMS]))
                transitions = [_transition_view(tr) for tr in window]
                facts_window = transitions
            else:
                tr_rows = db.execute(
                    """SELECT *
                       FROM improvement_transitions
                       WHERE proposal_id = ? AND id < ?
                       ORDER BY id DESC
                       LIMIT ?""",
                    (row["id"], transitions_before, MAX_TRANSITION_ITEMS + 1),
                ).fetchall()
                transitions_truncated = len(tr_rows) > MAX_TRANSITION_ITEMS
                window = list(reversed(tr_rows[:MAX_TRANSITION_ITEMS]))
                transitions = [_transition_view(tr) for tr in window]
                newest_rows = db.execute(
                    """SELECT *
                       FROM improvement_transitions
                       WHERE proposal_id = ?
                       ORDER BY id DESC
                       LIMIT ?""",
                    (row["id"], MAX_TRANSITION_ITEMS),
                ).fetchall()
                facts_window = [_transition_view(tr) for tr in reversed(newest_rows)]
            if transitions_truncated and transitions:
                transitions_next_before = transitions[0]["id"]

        return {
            "id": row["public_id"],
            "seq": row["id"],
            "revision": rev_row["revision"],
            "state": row["state"],
            "target_kind": rev_row["target_kind"],
            "target_name": rev_row["target_name"],
            "title": rev_row["title"],
            "rationale": rev_row["rationale"],
            "expected_benefit": rev_row["expected_benefit"],
            "before_document": before_doc,
            "before_truncated": False,
            "after_document": after_doc,
            "after_truncated": False,
            "diff": diff_text,
            "diff_truncated": diff_truncated,
            "base_revision": rev_row["base_revision"],
            "content_hash": rev_row["content_hash"],
            "risk": rev_row["risk"],
            "risk_notes": rev_row["risk_notes"],
            "checks": _parse_checks(rev_row["checks_json"]),
            "privacy_check": rev_row["privacy_check"],
            "rollback_plan": rev_row["rollback_plan"],
            "approval_command": _safe_approval_command(rev_row["approval_command"]),
            "evidence": evidence,
            "evidence_truncated": evidence_truncated,
            "batch": batch_summary,
            "pr": _derive_pr_facts(facts_window),
            "memory": _derive_memory_facts(facts_window),
            "transitions": transitions,
            "transitions_truncated": transitions_truncated,
            "transitions_next_before": transitions_next_before,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }


def list_batches(*, limit: int = 20, before: int | None = None) -> dict[str, object]:
    """Bounded, newest-first list of saved improvement review batches."""
    _validate_page_args(limit, before)
    clauses: list[str] = []
    params: list[object] = []
    if before is not None:
        clauses.append("id<?")
        params.append(before)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit + 1)

    with closing(connect("agent")) as db, transaction(db):
        if not _table_exists(db, "improvement_batches"):
            return {"batches": [], "next_before": None}
        rows = db.execute(
            f"SELECT * FROM improvement_batches {where} ORDER BY id DESC LIMIT ?",
            params,
        ).fetchall()
        has_more = len(rows) > limit
        page = rows[:limit]
        return {
            "batches": [_batch_view(db, row) for row in page],
            "next_before": page[-1]["id"] if has_more and page else None,
        }


def get_batch(identifier: str = "current") -> dict[str, object] | None:
    """Read the newest (`current`) or named (public_id or slot) batch."""
    if type(identifier) is not str or not _BATCH_ID_RE.fullmatch(identifier):
        raise ImprovementError("invalid_params", "invalid batch id")
    with closing(connect("agent")) as db, transaction(db):
        if not _table_exists(db, "improvement_batches"):
            return None
        if identifier == "current":
            row = db.execute(
                "SELECT * FROM improvement_batches ORDER BY id DESC LIMIT 1"
            ).fetchone()
        else:
            row = db.execute(
                "SELECT * FROM improvement_batches WHERE public_id=? OR slot=?",
                (identifier, identifier),
            ).fetchone()
        return _batch_view(db, row) if row is not None else None
