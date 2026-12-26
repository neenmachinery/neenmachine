"""Private correction ledger, proposal/batch workflow, read model, and retention (NM-265).

This module is the single owner of improvement SQL, public ids, validation,
secret/size rejection, active-event proof, `(event_id, class_key)` idempotency,
deterministic review selection, inert proposal batch preparation/finalization,
metadata-only activity projection, bounded read projections, and retention.
Callers (MCP tool adapters, APIs, automations, and tests) cross this seam
rather than writing SQL or duplicating validation rules.
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import logging
import re
import secrets
import sqlite3
import unicodedata
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from nm_core.db import DatabaseBusy, connect, transaction

from . import redaction
from .tapback import EVENT_PREFIX as _TAPBACK_EVENT_PREFIX

if TYPE_CHECKING:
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
ACTIVE_PROPOSAL_STATES = frozenset(PROPOSAL_STATES) - TERMINAL_PROPOSAL_STATES
EVIDENCE_BLOCKING_PROPOSAL_STATES = ACTIVE_PROPOSAL_STATES - {"needs_revision"}
RISKS = ("low", "medium", "high")
PRIVACY_CHECKS = ("passed", "warn", "failed", "unchecked")
BATCH_TRIGGERS = ("scheduled", "on_demand")
BATCH_DELIVERY_STATES = ("pending", "sent", "silent", "failed")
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
MAX_BATCH_PROPOSALS = 5
MAX_PROPOSALS_PER_TARGET_KIND = 2
MAX_LINKED_PROPOSALS = 20
MAX_CHECKS_ITEMS = 20
MAX_CHECK_TEXT_CHARS = 300
MAX_TARGET_NAME_CHARS = 128
MAX_TITLE_CHARS = 200
MAX_RATIONALE_CHARS = 1000
MAX_EXPECTED_BENEFIT_CHARS = 500
MAX_RISK_NOTES_CHARS = 500
MAX_ROLLBACK_PLAN_CHARS = 500
MAX_BASE_REVISION_CHARS = 128
MAX_BATCH_SUMMARY_CHARS = 500
MAX_APPROVAL_COMMAND_CHARS = 128
MAX_ACTIVITY_EXTRA_BYTES = 4096
MAX_MEMORY_CONTENT_BYTES = 4 * 1024
CORRECTION_RETENTION = timedelta(days=365)

MESSAGING_MEMORY_KINDS = ("people", "preferences", "routines", "threads", "commitments")
MEMORY_ENTRY_ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"
MEMORY_REVISION_PATTERN = r"^[0-9a-f]{64}$"
_MEMORY_ENTRY_ID_RE = re.compile(MEMORY_ENTRY_ID_PATTERN)
_MEMORY_REVISION_RE = re.compile(MEMORY_REVISION_PATTERN)
_ASCII_EDGE_WS = " \t\r\n"
_APPROVE_CMD_RE = re.compile(
    r"^approve (imp-[0-9]{1,18}) r([1-9][0-9]{0,17})$",
    re.ASCII,
)

CLASS_KEY_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,63}$"
CORRECTION_ID_PATTERN = r"^COR-[0-9]{1,18}$"
PROPOSAL_ID_PATTERN = r"^IMP-[0-9]{1,18}$"
BATCH_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
_WEEKLY_SLOT_PATTERN = r"^[0-9]{4}-W(?:0[1-9]|[1-4][0-9]|5[0-3])$"
_CLASS_KEY_RE = re.compile(CLASS_KEY_PATTERN)
_CORRECTION_ID_RE = re.compile(CORRECTION_ID_PATTERN)
_PROPOSAL_ID_RE = re.compile(PROPOSAL_ID_PATTERN)
_BATCH_ID_RE = re.compile(BATCH_ID_PATTERN)
_WEEKLY_SLOT_RE = re.compile(_WEEKLY_SLOT_PATTERN)
_OBSERVATION_FIELDS = frozenset(
    {"source", "area", "summary", "expected", "severity", "class_key"}
)
_PROPOSAL_DRAFT_REQUIRED = frozenset(
    {
        "target_kind",
        "target_name",
        "title",
        "rationale",
        "correction_ids",
        "after_document",
    }
)
_PROPOSAL_DRAFT_OPTIONAL = frozenset(
    {
        "expected_benefit",
        "before_document",
        "diff",
        "base_revision",
        "risk",
        "risk_notes",
        "checks",
        "rollback_plan",
    }
)
_PROPOSAL_DRAFT_FIELDS = _PROPOSAL_DRAFT_REQUIRED | _PROPOSAL_DRAFT_OPTIONAL
_SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}
Source = Literal["operator_correction", "self_observed"]
Area = Literal["memory", "skill", "role", "prompt", "code", "workflow"]
Severity = Literal["low", "medium", "high", "critical"]
CorrectionState = Literal["pending", "linked", "resolved", "dismissed"]
TargetKind = Literal["memory", "skill", "role", "prompt", "code"]
Risk = Literal["low", "medium", "high"]
BatchTrigger = Literal["scheduled", "on_demand"]
BatchDeliveryState = Literal["pending", "sent", "silent", "failed"]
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
        trigger_kind TEXT NOT NULL DEFAULT 'scheduled' CHECK (trigger_kind IN ('scheduled', 'on_demand')),
        activity_event_id INTEGER,
        watch_hit_id INTEGER,
        main_event_id TEXT,
        delivery_state TEXT NOT NULL DEFAULT 'pending' CHECK (delivery_state IN ('pending', 'sent', 'silent', 'failed')),
        delivery_message_id TEXT,
        summary TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS improvement_batches_main_event_unique
        ON improvement_batches(main_event_id)
        WHERE main_event_id IS NOT NULL""",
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
    """CREATE TRIGGER IF NOT EXISTS improvement_batch_items_immutable
        BEFORE UPDATE ON improvement_batch_items
        BEGIN
            SELECT RAISE(ABORT, 'improvement_batch_items rows are immutable');
        END""",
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
    # NM-265 S7: one row per host-spawned code child (worker or reviewer).
    # Ids, hashes, refs, and enums only: never brief, report, or review text.
    """CREATE TABLE IF NOT EXISTS improvement_code_children (
        operation_id TEXT PRIMARY KEY,
        proposal_id INTEGER NOT NULL,
        proposal_revision INTEGER NOT NULL CHECK (proposal_revision >= 1),
        role TEXT NOT NULL CHECK (role IN ('worker', 'reviewer')),
        attempt INTEGER NOT NULL CHECK (attempt >= 1),
        head_sha TEXT,
        pr_number INTEGER,
        branch TEXT NOT NULL,
        worktree_name TEXT NOT NULL,
        base TEXT NOT NULL,
        repository TEXT NOT NULL,
        task_sha256 TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN (
            'spawn_pending', 'spawn_unknown', 'spawned', 'ended', 'refused'
        )),
        run_id TEXT,
        base_sha TEXT,
        child_status TEXT,
        report_status TEXT,
        report_head_sha TEXT,
        verdict TEXT,
        error_code TEXT,
        approval_id INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (proposal_id, proposal_revision, role, head_sha, attempt),
        FOREIGN KEY (proposal_id, proposal_revision)
            REFERENCES improvement_proposal_revisions(proposal_id, revision)
            ON DELETE CASCADE
    )""",
    """CREATE INDEX IF NOT EXISTS improvement_code_children_run
        ON improvement_code_children(run_id) WHERE run_id IS NOT NULL""",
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
class ProposalDraft:
    """Candidate inert proposal supplied to `prepare_batch`; host owns ids/state."""

    target_kind: TargetKind
    target_name: str
    title: str
    rationale: str
    correction_ids: tuple[str, ...]
    after_document: str
    expected_benefit: str = ""
    before_document: str | None = None
    diff: str | None = None
    base_revision: str | None = None
    risk: Risk = "low"
    risk_notes: str = ""
    checks: tuple[str, ...] = ()
    rollback_plan: str = ""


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
    if redaction.redact(value) != value:
        return True
    stripped = "".join(ch for ch in value if unicodedata.category(ch) != "Cf")
    return stripped != value and redaction.redact(stripped) != stripped


def _normalize_line(value: object, field: str, limit: int) -> str:
    cleaned = _normalize_text(value, field, limit)
    if "\n" in cleaned or "\t" in cleaned:
        raise ImprovementError(
            "invalid_params", f"{field} must be a single line without tabs"
        )
    return cleaned


def _normalize_optional_text(value: object, field: str, limit: int) -> str:
    if type(value) is not str:
        raise ImprovementError("invalid_params", f"{field} must be a string")
    if len(value) > limit:
        raise ImprovementError("field_too_large", f"{field} exceeds {limit} characters")
    raw = value.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = "".join(ch for ch in raw if unicodedata.category(ch) != "Cf").strip()
    if _has_secret(raw) or _has_secret(cleaned):
        raise ImprovementError(
            "secret_detected", f"{field} holds a secret-like or sensitive value"
        )
    if not cleaned:
        for ch in raw:
            if ch not in ("\n", "\t", " ") and (
                ord(ch) < 32 or ord(ch) == 127 or unicodedata.category(ch) == "Cc"
            ):
                raise ImprovementError(
                    "invalid_params",
                    f"{field} contains unsupported control characters",
                )
        return ""
    for ch in cleaned:
        if ch not in ("\n", "\t") and (
            ord(ch) < 32 or ord(ch) == 127 or unicodedata.category(ch) == "Cc"
        ):
            raise ImprovementError(
                "invalid_params", f"{field} contains unsupported control characters"
            )
    return cleaned


def _validate_slot(value: object, field: str = "slot") -> str:
    if type(value) is not str:
        raise ImprovementError("invalid_params", f"{field} must be a string")
    if len(value) > 64:
        raise ImprovementError("field_too_large", f"{field} exceeds 64 characters")
    if not _BATCH_ID_RE.fullmatch(value) or value.lower() == "current":
        raise ImprovementError(
            "invalid_params",
            f"{field} must be 1 to 64 ASCII letters, digits, underscores, or hyphens and not 'current'",
        )
    if _has_secret(value):
        raise ImprovementError(
            "secret_detected", f"{field} holds a secret-like or sensitive value"
        )
    return value


def _validate_positive_int(value: object, field: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise ImprovementError("invalid_params", f"{field} must be a positive integer")
    return value


def _validate_correction_ids(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or isinstance(value, (str, bytes)):
        raise ImprovementError("invalid_params", "correction_ids must be a list")
    if not value:
        raise ImprovementError(
            "invalid_params", "correction_ids must include at least one correction id"
        )
    if len(value) > MAX_EVIDENCE_ITEMS:
        raise ImprovementError(
            "field_too_large",
            f"correction_ids exceeds {MAX_EVIDENCE_ITEMS} items",
        )
    seen: set[str] = set()
    ordered: list[str] = []
    for item in value:
        if type(item) is not str or not _CORRECTION_ID_RE.fullmatch(item):
            raise ImprovementError("invalid_params", "invalid correction id")
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return tuple(ordered)


def _validate_checks(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or isinstance(value, (str, bytes)):
        raise ImprovementError("invalid_params", "checks must be a list of strings")
    if len(value) > MAX_CHECKS_ITEMS:
        raise ImprovementError(
            "field_too_large", f"checks exceeds {MAX_CHECKS_ITEMS} items"
        )
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in value:
        line = _normalize_line(item, "checks", MAX_CHECK_TEXT_CHARS)
        if line not in seen:
            seen.add(line)
            cleaned.append(line)
    return tuple(cleaned)


def _validate_proposal_draft(
    draft: ProposalDraft | Mapping[str, object],
) -> ProposalDraft:
    if isinstance(draft, ProposalDraft):
        raw: Mapping[str, object] = {
            "target_kind": draft.target_kind,
            "target_name": draft.target_name,
            "title": draft.title,
            "rationale": draft.rationale,
            "correction_ids": list(draft.correction_ids),
            "after_document": draft.after_document,
            "expected_benefit": draft.expected_benefit,
            "before_document": draft.before_document,
            "diff": draft.diff,
            "base_revision": draft.base_revision,
            "risk": draft.risk,
            "risk_notes": draft.risk_notes,
            "checks": list(draft.checks),
            "rollback_plan": draft.rollback_plan,
        }
    elif isinstance(draft, Mapping):
        keys = set(draft.keys())
        if not _PROPOSAL_DRAFT_REQUIRED <= keys or not keys <= _PROPOSAL_DRAFT_FIELDS:
            raise ImprovementError(
                "invalid_params",
                "proposal fields do not match the allowed inert schema",
            )
        raw = draft
    else:
        raise ImprovementError("invalid_params", "proposal must be a mapping")

    target_kind = raw["target_kind"]
    if type(target_kind) is not str or target_kind not in TARGET_KINDS:
        raise ImprovementError("invalid_params", "unsupported proposal target_kind")
    risk = raw.get("risk", "low")
    if type(risk) is not str or risk not in RISKS:
        raise ImprovementError("invalid_params", "unsupported proposal risk")

    target_name = _normalize_line(
        raw["target_name"], "target_name", MAX_TARGET_NAME_CHARS
    )
    title = _normalize_line(raw["title"], "title", MAX_TITLE_CHARS)
    rationale = _normalize_text(raw["rationale"], "rationale", MAX_RATIONALE_CHARS)
    expected_benefit = _normalize_optional_text(
        raw.get("expected_benefit", ""),
        "expected_benefit",
        MAX_EXPECTED_BENEFIT_CHARS,
    )
    risk_notes = _normalize_optional_text(
        raw.get("risk_notes", ""), "risk_notes", MAX_RISK_NOTES_CHARS
    )
    rollback_plan = _normalize_optional_text(
        raw.get("rollback_plan", ""), "rollback_plan", MAX_ROLLBACK_PLAN_CHARS
    )
    base_raw = raw.get("base_revision")
    base_revision = (
        None
        if base_raw is None
        else _normalize_line(base_raw, "base_revision", MAX_BASE_REVISION_CHARS)
    )
    correction_ids = _validate_correction_ids(raw["correction_ids"])
    checks = _validate_checks(raw.get("checks", ()))

    before_doc = raw.get("before_document")
    after_doc = raw["after_document"]
    stored_diff = raw.get("diff")
    if target_kind == "memory":
        _validate_memory_revision(
            target_name,
            base_revision=base_revision,
            before_document=before_doc,
            after_document=after_doc,
            diff=stored_diff,
        )
    else:
        if type(after_doc) is not str:
            raise ImprovementError("invalid_params", "after_document must be a string")
        before_doc, after_doc, stored_diff = validate_revision_documents(
            before_document=before_doc, after_document=after_doc, diff=stored_diff
        )
        assert after_doc is not None
        if _document_is_blank(after_doc):
            raise ImprovementError("invalid_params", "after_document must not be blank")
        if target_kind == PROMPT_KIND:
            _validate_library_revision(
                target_kind,
                target_name,
                before_document=before_doc,
                after_document=after_doc,
                base_revision=base_revision,
                diff=stored_diff,
            )

    return ProposalDraft(
        target_kind=target_kind,
        target_name=target_name,
        title=title,
        rationale=rationale,
        correction_ids=correction_ids,
        after_document=after_doc,
        expected_benefit=expected_benefit,
        before_document=before_doc,
        diff=stored_diff,
        base_revision=base_revision,
        risk=risk,
        risk_notes=risk_notes,
        checks=checks,
        rollback_plan=rollback_plan,
    )


def compute_content_hash(
    *,
    target_kind: str,
    target_name: str,
    base_revision: str | None,
    before_document: str | None,
    after_document: str | None,
    diff: str | None,
) -> str:
    canonical = json.dumps(
        {
            "target_kind": target_kind,
            "target_name": target_name,
            "base_revision": base_revision,
            "before_document": before_document,
            "after_document": after_document,
            "diff": diff,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _content_hash(draft: ProposalDraft) -> str:
    return compute_content_hash(
        target_kind=draft.target_kind,
        target_name=draft.target_name,
        base_revision=draft.base_revision,
        before_document=draft.before_document,
        after_document=draft.after_document,
        diff=draft.diff,
    )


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
    from .main_thread import Delivery

    if active_event is None:
        raise ImprovementError("no_active_event", "an active event is required")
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
        released = _release_held_prompts(db, _utc_now(at))
        pruned = _prune_db(db, at=at)
    if released:
        _LOG.info("released %d held prompt proposals for revision", released)
    if pruned:
        _LOG.info("pruned %d improvement corrections", pruned)
    return pruned


def _release_held_prompts(db, now: str) -> int:
    """NM-265 S6: prompt proposals held as `blocked_engine_feature` were
    drafted with no learned part to compare against. Move each to
    `needs_revision` once, returning its evidence for a new draft against the
    live learned part. Idempotent; the state stays valid for older releases."""
    held = db.execute(
        """SELECT id, current_revision FROM improvement_proposals
           WHERE state='blocked_engine_feature' ORDER BY id"""
    ).fetchall()
    for pid, revision in held:
        _set_proposal_outcome(
            db, pid, revision, "blocked_engine_feature", "needs_revision", now
        )
        db.execute(
            """INSERT INTO improvement_transitions
                 (proposal_id, proposal_revision, actor, from_state, to_state,
                  result, detail, created_at)
               VALUES (?, ?, 'system', 'blocked_engine_feature', 'needs_revision',
                       'stale', ?, ?)""",
            (
                pid,
                revision,
                "Engine support available; re-propose against the live learned section.",
                now,
            ),
        )
    return len(held)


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


def _document_is_blank(text: str) -> bool:
    return not "".join(ch for ch in text if unicodedata.category(ch) != "Cf").strip()


def _check_utf8_bytes(value: object, field: str, max_bytes: int) -> str | None:
    if value is None:
        return None
    if type(value) is not str:
        raise ImprovementError("invalid_params", f"{field} must be a string")
    # Every UTF-8 character encodes to >= 1 byte, so reject huge strings in O(1).
    if len(value) <= max_bytes:
        try:
            if len(value.encode("utf-8")) <= max_bytes:
                return value
        except UnicodeEncodeError:
            raise ImprovementError(
                "invalid_params", f"{field} must be valid UTF-8"
            ) from None
    raise ImprovementError(
        "field_too_large", f"{field} exceeds {max_bytes} UTF-8 bytes"
    )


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
        if text is None:
            continue
        if "\x00" in text or any(
            ch not in ("\n", "\r", "\t")
            and (ord(ch) < 32 or ord(ch) == 127 or unicodedata.category(ch) == "Cc")
            for ch in text
        ):
            raise ImprovementError(
                "invalid_params", f"{field} contains unsupported control characters"
            )
        if _has_secret(text):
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
            if row["pr_head_sha"] != head_sha:
                # Review and CI facts belong to one head; a new head has none yet.
                review_verdict = ci_state = None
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


def _derive_library_facts(
    db,
    proposal_db_id: int,
    target_kind: str,
    public_id: str,
    state: str,
) -> dict[str, object] | None:
    """Installed revision, activation scope, and rollback command of an
    applied skill, role, or prompt proposal (metadata only), from its latest
    apply transition, wherever it falls in the displayed history. A prompt
    change also says whether the resident loaded it (`activation`)."""
    if target_kind not in LIBRARY_KINDS:
        return None
    applied = None
    if _table_exists(db, "improvement_transitions"):
        applied = db.execute(
            """SELECT target_revision_after, activation_scope
               FROM improvement_transitions
               WHERE proposal_id = ? AND to_state = 'applied'
                 AND result = 'done' AND from_state != 'applied'
               ORDER BY id DESC
               LIMIT 1""",
            (proposal_db_id,),
        ).fetchone()
    installed = applied["target_revision_after"] if applied is not None else None
    return {
        "installed_revision": installed if state == "applied" else None,
        "activation_scope": applied["activation_scope"] if applied else None,
        "rollback_command": f"rollback {public_id}" if state == "applied" else None,
        "activation": (
            _activation_facts(db, proposal_db_id, state)
            if target_kind == PROMPT_KIND and applied is not None
            else None
        ),
    }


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
    from . import code_flow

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
                   WHERE bi.proposal_id = ? AND bi.proposal_revision = ?
                   ORDER BY b.id DESC
                   LIMIT 1""",
                (row["id"], target_revision),
            ).fetchone()
            if batch_row is None and revision is None:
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
            "library": _derive_library_facts(
                db, row["id"], rev_row["target_kind"], row["public_id"], row["state"]
            ),
            "code": (
                code_flow.detail_facts(db, row["id"], rev_row["revision"])
                if rev_row["target_kind"] == "code"
                else None
            ),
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


def _corr_sort_key(row) -> tuple[datetime, int]:
    return (
        _parse_utc_dt(row["created_at"]) or datetime.max.replace(tzinfo=UTC),
        row["id"],
    )


def _match_revisable_proposals(db, selected):
    """Map each selected evidence group to its unique `needs_revision` proposal, if any."""
    if not (
        selected
        and _table_exists(db, "improvement_proposals")
        and _table_exists(db, "improvement_proposal_revisions")
        and _table_exists(db, "improvement_proposal_evidence")
    ):
        return [None for _ in selected]
    nr_rows = db.execute(
        """SELECT p.id, p.public_id, p.current_revision, r.target_kind
           FROM improvement_proposals p
           JOIN improvement_proposal_revisions r
             ON r.proposal_id = p.id AND r.revision = p.current_revision
           WHERE p.state = 'needs_revision'"""
    ).fetchall()
    if not nr_rows:
        return [None for _ in selected]
    nr_ids = [row["id"] for row in nr_rows]
    marks = ",".join("?" for _ in nr_ids)
    ev_rows = db.execute(
        f"""SELECT e.proposal_id, e.proposal_revision, e.correction_id, c.state AS corr_state
            FROM improvement_proposal_evidence e
            JOIN improvement_corrections c ON c.id = e.correction_id
            WHERE e.proposal_id IN ({marks})""",
        nr_ids,
    ).fetchall()
    nr_by_id = {row["id"]: row for row in nr_rows}
    ev_all: dict[int, set[int]] = {}
    ev_active: dict[int, set[int]] = {}
    for ev in ev_rows:
        prop = nr_by_id.get(ev["proposal_id"])
        if prop is None or ev["proposal_revision"] != prop["current_revision"]:
            continue
        ev_all.setdefault(ev["proposal_id"], set()).add(ev["correction_id"])
        if ev["corr_state"] not in TERMINAL_CORRECTION_STATES:
            ev_active.setdefault(ev["proposal_id"], set()).add(ev["correction_id"])

    matches = []
    claimed: set[int] = set()
    for kind, _key, evidence in selected:
        group_ids = {c["id"] for c in evidence}
        overlapping = [
            prop for prop in nr_rows if ev_all.get(prop["id"], set()) & group_ids
        ]
        if len(overlapping) == 1:
            prop = overlapping[0]
            pid = prop["id"]
            active_ev = ev_active.get(pid, set())
            if (
                pid not in claimed
                and prop["target_kind"] == kind
                and active_ev
                and active_ev <= group_ids
            ):
                claimed.add(pid)
                matches.append(prop)
                continue
        matches.append(None)
    return matches


def _no_blocking_evidence(states: frozenset[str]) -> str:
    # State names are closed, module-owned constants, not user input.
    blocking = ", ".join(f"'{state}'" for state in sorted(states))
    return f"""NOT EXISTS (SELECT 1 FROM improvement_proposal_evidence e
               JOIN improvement_proposals p ON p.id=e.proposal_id
               WHERE e.correction_id=c.id AND p.state IN ({blocking}))"""


def _review_plan(db):
    if not _table_exists(db):
        return [], 0, 0, 0
    rows = db.execute(
        f"""SELECT c.* FROM improvement_corrections c WHERE c.state='pending'
           AND {_no_blocking_evidence(EVIDENCE_BLOCKING_PROPOSAL_STATES)}"""
    ).fetchall()
    selected, overflow, combined = _select_review_groups(rows)
    revisable = _match_revisable_proposals(db, selected)
    planned = [
        (kind, key, evidence, revises)
        for (kind, key, evidence), revises in zip(selected, revisable, strict=True)
    ]
    excluded = db.execute(
        "SELECT count(*) FROM improvement_corrections WHERE state='pending'"
    ).fetchone()[0] - len(rows)
    return planned, overflow, combined, excluded


def _select_review_groups(rows):
    """Plan from ledger facts only. No draft can affect grouping, order or caps."""
    groups = {}
    for row in rows:
        kind = "code" if row["area"] == "workflow" else row["area"]
        groups.setdefault((kind, row["class_key"]), []).append(row)

    def priority(members):
        return (
            not any(m["confirmed"] for m in members),
            min(_SEVERITY_RANK[m["severity"]] for m in members),
            min(map(_corr_sort_key, members)),
        )

    chosen = []
    counts = Counter()
    for (kind, key), members in sorted(
        groups.items(), key=lambda pair: priority(pair[1])
    ):
        if (
            len(chosen) == MAX_BATCH_PROPOSALS
            or counts[kind] == MAX_PROPOSALS_PER_TARGET_KIND
        ):
            continue
        evidence = sorted(members, key=lambda row: priority([row]))[:MAX_EVIDENCE_ITEMS]
        chosen.append((kind, key, evidence))
        counts[kind] += 1
    return chosen, len(groups) - len(chosen), sum(len(e) - 1 for _, _, e in chosen)


def prepare_review() -> dict[str, object]:
    """Read the exact evidence groups to draft; propose rechecks the live ledger."""
    with closing(connect("agent")) as db, transaction(db):
        selected, overflow, _, excluded = _review_plan(db)
    return {
        "groups": [
            {
                "target_kind": kind,
                "class_key": key,
                "proposal_id": revises["public_id"] if revises is not None else None,
                "proposal_revision": (
                    revises["current_revision"] if revises is not None else None
                ),
                "corrections": [
                    {
                        "id": c["public_id"],
                        "severity": c["severity"],
                        "confirmed": bool(c["confirmed"]),
                        "summary": c["summary"][:120],
                        "expected": c["expected"][:120],
                    }
                    for c in evidence
                ],
            }
            for kind, key, evidence, revises in selected
        ],
        "overflow_count": overflow,
        "excluded_active_corrections": excluded,
    }


def _match_drafts(selected, drafts):
    by_ids = {frozenset(d.correction_ids): d for d in drafts}
    if len(drafts) == len(by_ids) == len(selected):
        matched = []
        for kind, ids in selected:
            draft = by_ids.get(frozenset(ids))
            if draft is None or draft.target_kind != kind:
                break
            matched.append(draft)
        else:
            return matched
    raise ImprovementError(
        "invalid_selection", "submit exactly the current review groups and target kinds"
    )


@dataclass(frozen=True)
class _ReviewEvent:
    id: str
    slot: str
    trigger: BatchTrigger
    activity_id: int | None = None
    hit_id: int | None = None


def scheduled_review_slot(activity):
    """Read the ISO-week key from the canonical schedule activity identity."""
    external = activity.get("external_id")
    if (
        activity.get("source") == "schedule"
        and activity.get("kind") == "improvement-review"
        and isinstance(external, str)
    ):
        slot = external.removeprefix("improvement-review:")
        if slot != external and _WEEKLY_SLOT_RE.fullmatch(slot):
            return slot
    return None


def _scheduled_review(db, event):
    context = json.loads(event["context"] or "{}")
    if context.get("kind") != "watch_hit":
        return None
    payload = context.get("payload")
    if not isinstance(payload, dict):
        return None
    watcher, activity = payload.get("watcher"), payload.get("event")
    if not isinstance(watcher, dict) or not isinstance(activity, dict):
        return None
    if (
        watcher.get("name") != "improvement-review"
        or watcher.get("created_by") != "operator"
        or payload.get("judge") is not None
    ):
        return None
    slot = scheduled_review_slot(activity)
    if slot is None:
        return None
    activity_id = activity.get("id")
    if (
        type(activity_id) is not int
        or activity_id < 1
        or type(watcher.get("id")) is not int
    ):
        return None
    # Enqueue commits before the watcher records the hit. The stored event is
    # authoritative; the watcher attaches its exact hit if it commits later.
    hit = (
        db.execute(
            "SELECT id FROM watch_hits WHERE main_event_id=? AND watcher_id=? AND activity_id=?",
            (event["id"], watcher["id"], activity_id),
        ).fetchone()
        if _table_exists(db, "watch_hits")
        else None
    )
    return _ReviewEvent(
        event["id"], slot, "scheduled", activity_id, hit["id"] if hit else None
    )


def _resolve_review_event(db, active_event):
    event_id = _event_id(active_event)
    event = (
        db.execute(
            "SELECT id, channel, state, context FROM main_thread_events WHERE id=?",
            (event_id,),
        ).fetchone()
        if _table_exists(db, "main_thread_events")
        else None
    )
    if event is None or event["state"] not in ACTIVE_EVENT_STATES:
        raise ImprovementError("no_active_event", "active event is no longer running")
    if event["channel"] in OPERATOR_CHANNELS:
        return _ReviewEvent(
            event_id, _validate_slot(f"on-demand-{event_id}"), "on_demand"
        )
    if event["channel"] == "host" and (review := _scheduled_review(db, event)):
        return review
    raise ImprovementError(
        "not_review_event", "this event cannot prepare an improvement batch"
    )


def _actionable_count(items):
    return sum(
        item["state"] == "pending" and bool(item["approval_command"]) for item in items
    )


def delivery_text(batch):
    commands = [
        item["approval_command"]
        for item in batch["items"]
        if item["state"] == "pending" and item["approval_command"]
    ]
    return (
        "\n".join(
            [
                f"self-improvement review: {batch['id']}",
                *commands,
                "full details are in agent improvements.",
            ]
        )
        if commands
        else None
    )


def batch_activity_event(batch: Mapping[str, object]) -> dict[str, object]:
    """Project a saved batch into a strict metadata-only activity ingest payload.

    Contains only ids, target kinds, states, batch counts, and a generated
    non-sensitive title. Never includes correction summaries, expected behavior,
    documents, diffs, batch prose summaries, transcripts, or secrets.
    """
    batch_id = batch.get("id")
    slot = batch.get("slot")
    trigger_kind = batch.get("trigger_kind")
    delivery_state = batch.get("delivery_state")
    created_at = batch.get("created_at")
    items = batch.get("items")
    if type(batch_id) is not str or not _BATCH_ID_RE.fullmatch(batch_id):
        raise ImprovementError("invalid_params", "invalid batch id")
    slot_clean = _validate_slot(slot)
    if type(trigger_kind) is not str or trigger_kind not in BATCH_TRIGGERS:
        raise ImprovementError("invalid_params", "invalid batch trigger_kind")
    if type(delivery_state) is not str or delivery_state not in BATCH_DELIVERY_STATES:
        raise ImprovementError("invalid_params", "invalid batch delivery_state")
    occurred_at = _parse_iso_utc(created_at, "created_at")
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        raise ImprovementError("invalid_params", "invalid batch items")

    proposal_ids: list[str] = []
    proposal_revisions: list[str] = []
    target_kinds: list[str] = []
    states: list[str] = []
    actionable = 0
    for item in items[:MAX_BATCH_PROPOSALS]:
        if not isinstance(item, Mapping):
            raise ImprovementError("invalid_params", "invalid batch item")
        pid = item.get("proposal_id")
        rev = item.get("proposal_revision")
        tk = item.get("target_kind")
        st = item.get("state")
        if type(pid) is not str or not _PROPOSAL_ID_RE.fullmatch(pid):
            raise ImprovementError("invalid_params", "invalid batch proposal id")
        if type(rev) is not int or rev < 1:
            raise ImprovementError("invalid_params", "invalid batch proposal revision")
        if type(tk) is not str or tk not in TARGET_KINDS:
            raise ImprovementError("invalid_params", "invalid batch target_kind")
        if type(st) is not str or st not in PROPOSAL_STATES:
            raise ImprovementError("invalid_params", "invalid batch proposal state")
        proposal_ids.append(pid)
        proposal_revisions.append(f"{pid}:r{rev}")
        if tk not in target_kinds:
            target_kinds.append(tk)
        if st not in states:
            states.append(st)
        if st == "pending" and item.get("approval_command"):
            actionable += 1

    count = len(proposal_ids)
    noun = "proposal" if count == 1 else "proposals"
    title = f"improvement batch {batch_id} ready ({count} {noun})"
    external_id = f"improvement_batch_ready:{batch_id}"

    activity_id = _validate_positive_int(
        batch.get("activity_event_id"), "activity_event_id"
    )
    watch_hit_id = _validate_positive_int(batch.get("watch_hit_id"), "watch_hit_id")
    main_event_id = batch.get("main_event_id")
    if main_event_id is not None and (
        type(main_event_id) is not str or not 1 <= len(main_event_id) <= 128
    ):
        raise ImprovementError("invalid_params", "invalid main_event_id")

    extra: dict[str, str | int | bool | None] = {
        "batch_id": batch_id,
        "slot": slot_clean,
        "trigger_kind": trigger_kind,
        "delivery_state": delivery_state,
        "proposal_count": count,
        "actionable_count": actionable,
        "proposal_ids": ",".join(proposal_ids),
        "proposal_revisions": ",".join(proposal_revisions),
        "target_kinds": ",".join(sorted(target_kinds)),
        "states": ",".join(sorted(states)),
        "activity_event_id": activity_id,
        "watch_hit_id": watch_hit_id,
        "main_event_id": main_event_id,
    }
    encoded_extra = json.dumps(extra, separators=(",", ":"), allow_nan=False)
    if len(encoded_extra.encode("utf-8")) > MAX_ACTIVITY_EXTRA_BYTES:
        raise ImprovementError(
            "field_too_large", "activity batch metadata exceeds allowed size"
        )
    check_texts = [title, external_id, encoded_extra] + [
        value for value in extra.values() if isinstance(value, str)
    ]
    if any(_has_secret(text) for text in check_texts):
        raise ImprovementError(
            "secret_detected", "activity batch metadata holds a secret-like value"
        )
    return {
        "source": "agent",
        "kind": "improvement_batch_ready",
        "title": title,
        "occurred_at": occurred_at,
        "external_id": external_id,
        "extra": extra,
    }


def prepare_batch(
    proposals: Sequence[ProposalDraft | Mapping[str, object]],
    active_event: ActiveEvent | Delivery | None,
    *,
    summary: str = "",
    at: datetime | None = None,
    emit_activity: Callable[[dict[str, object]], object] | None = None,
) -> dict[str, object]:
    """Record the exact host-selected groups once for the verified active event."""
    clean_summary = _normalize_optional_text(
        summary, "summary", MAX_BATCH_SUMMARY_CHARS
    )
    if not isinstance(proposals, Sequence) or isinstance(proposals, (str, bytes)):
        raise ImprovementError("invalid_params", "proposals must be a list")
    if len(proposals) > MAX_BATCH_PROPOSALS:
        raise ImprovementError("invalid_selection", "too many proposals for one batch")
    drafts = [_validate_proposal_draft(item) for item in proposals]
    with closing(connect("agent")) as db, transaction(db, write=True):
        _ensure_schema(db)
        review = _resolve_review_event(db, active_event)
        existing = db.execute(
            "SELECT * FROM improvement_batches WHERE slot=?", (review.slot,)
        ).fetchone()
        if existing is not None:
            if existing["main_event_id"] != review.id:
                raise ImprovementError(
                    "invalid_state", "review slot already belongs to another event"
                )
            view = _batch_view(db, existing)
            _match_drafts(_saved_selection(db, existing["id"]), drafts)
            return _batch_receipt(view, created=False)
        if db.execute(
            "SELECT 1 FROM main_thread_messages WHERE event_id=?", (review.id,)
        ).fetchone():
            raise ImprovementError(
                "invalid_state", "review must be prepared before message()"
            )
        selected, overflow, combined, excluded = _review_plan(db)
        matched = _match_drafts(
            [
                (kind, [c["public_id"] for c in evidence])
                for kind, _, evidence, _ in selected
            ],
            drafts,
        )
        view = _persist_batch(
            db,
            review,
            [
                (draft, evidence, revises)
                for draft, (_, _, evidence, revises) in zip(
                    matched, selected, strict=True
                )
            ],
            clean_summary,
            _utc_now(at),
        )

    if emit_activity is not None:
        try:
            emit_activity(batch_activity_event(view))
        except Exception as exc:  # noqa: BLE001 - activity failure never drops committed batch
            _LOG.warning(
                "improvement batch activity emit skipped: %s", type(exc).__name__
            )
    return _batch_receipt(
        view, created=True, overflow=overflow, combined=combined, excluded=excluded
    )


def _saved_selection(db, batch_id):
    grouped = {}
    for row in db.execute(
        """SELECT bi.position, r.target_kind, c.public_id
           FROM improvement_batch_items bi
           JOIN improvement_proposal_revisions r
             ON r.proposal_id = bi.proposal_id AND r.revision = bi.proposal_revision
           JOIN improvement_proposal_evidence e
             ON e.proposal_id = bi.proposal_id AND e.proposal_revision = bi.proposal_revision
           JOIN improvement_corrections c ON c.id = e.correction_id
           WHERE bi.batch_id=?""",
        (batch_id,),
    ):
        _, ids = grouped.setdefault(row["position"], (row["target_kind"], []))
        ids.append(row["public_id"])
    return list(grouped.values())


def _batch_receipt(view, *, created, overflow=0, combined=0, excluded=0):
    return view | {
        "created": created,
        "actionable_count": _actionable_count(view["items"]),
        "overflow_count": overflow,
        "excluded_count": excluded,
        "combined_duplicates": combined,
    }


def _persist_batch(db, review, selected, clean_summary, created_at):
    batch_proposals: list[tuple[int, int]] = []
    linked_corr_ids: set[int] = set()
    for draft, corrs, revises in selected:
        initial_state: ProposalState = "pending"
        content_hash = _content_hash(draft)
        if revises is None:
            placeholder = f"tmp-{uuid4().hex}"
            pcur = db.execute(
                """INSERT INTO improvement_proposals (
                    public_id, current_revision, state, created_at, updated_at, terminal_at
                ) VALUES (?, 1, ?, ?, ?, NULL)""",
                (placeholder, initial_state, created_at, created_at),
            )
            pid = pcur.lastrowid
            public_id = f"IMP-{pid:03d}"
            db.execute(
                "UPDATE improvement_proposals SET public_id=? WHERE id=?",
                (public_id, pid),
            )
            revision = 1
            from_state: str | None = None
            detail_note = "Prepared inert proposal in review batch."
        else:
            pid = revises["id"]
            public_id = revises["public_id"]
            old_rev = revises["current_revision"]
            revision = old_rev + 1
            from_state = "needs_revision"
            detail_note = "Prepared revised inert proposal in review batch."

        approval_command = f"approve {public_id} r{revision}"
        db.execute(
            """INSERT INTO improvement_proposal_revisions (
                proposal_id, revision, target_kind, target_name, title,
                rationale, expected_benefit, before_document, after_document,
                diff, base_revision, content_hash, risk, risk_notes,
                checks_json, privacy_check, rollback_plan, approval_command,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'passed', ?, ?, ?)""",
            (
                pid,
                revision,
                draft.target_kind,
                draft.target_name,
                draft.title,
                draft.rationale,
                draft.expected_benefit,
                draft.before_document,
                draft.after_document,
                draft.diff,
                draft.base_revision,
                content_hash,
                draft.risk,
                draft.risk_notes,
                json.dumps(list(draft.checks), ensure_ascii=False),
                draft.rollback_plan,
                approval_command,
                created_at,
            ),
        )
        for corr in corrs:
            db.execute(
                """INSERT INTO improvement_proposal_evidence (
                    proposal_id, proposal_revision, correction_id
                ) VALUES (?, ?, ?)""",
                (pid, revision, corr["id"]),
            )
            linked_corr_ids.add(corr["id"])
        if revises is not None:
            updated = db.execute(
                """UPDATE improvement_proposals
                   SET current_revision=?, state=?, updated_at=?, terminal_at=NULL
                   WHERE id=? AND current_revision=? AND state='needs_revision'""",
                (revision, initial_state, created_at, pid, old_rev),
            )
            if updated.rowcount != 1:
                raise ImprovementError(
                    "conflict", "proposal state changed during revision"
                )
        db.execute(
            """INSERT INTO improvement_transitions (
                proposal_id, proposal_revision, actor, operator_event_id,
                from_state, to_state, result, detail, created_at
            ) VALUES (?, ?, 'agent', NULL, ?, ?, 'done', ?, ?)""",
            (pid, revision, from_state, initial_state, detail_note, created_at),
        )
        batch_proposals.append((pid, revision))

    if linked_corr_ids:
        ordered_ids = sorted(linked_corr_ids)
        for start in range(0, len(ordered_ids), 400):
            chunk = ordered_ids[start : start + 400]
            marks = ",".join("?" for _ in chunk)
            db.execute(
                f"""UPDATE improvement_corrections
                    SET state='linked', terminal_at=NULL
                    WHERE id IN ({marks}) AND state='pending'""",
                chunk,
            )

    delivery_state: BatchDeliveryState = "pending" if batch_proposals else "silent"
    b_placeholder = f"tmp-{uuid4().hex}"
    bcur = db.execute(
        """INSERT INTO improvement_batches (
            public_id, slot, trigger_kind, activity_event_id, watch_hit_id,
            main_event_id, delivery_state, delivery_message_id, summary, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)""",
        (
            b_placeholder,
            review.slot,
            review.trigger,
            review.activity_id,
            review.hit_id,
            review.id,
            delivery_state,
            clean_summary,
            created_at,
        ),
    )
    bid = bcur.lastrowid
    batch_public_id = f"BAT-{bid:03d}"
    db.execute(
        "UPDATE improvement_batches SET public_id=? WHERE id=?",
        (batch_public_id, bid),
    )
    for position, (pid, rev) in enumerate(batch_proposals, start=1):
        db.execute(
            """INSERT INTO improvement_batch_items (
                batch_id, position, proposal_id, proposal_revision
            ) VALUES (?, ?, ?, ?)""",
            (bid, position, pid, rev),
        )
    stored_batch = db.execute(
        "SELECT * FROM improvement_batches WHERE id=?", (bid,)
    ).fetchone()
    view = _batch_view(db, stored_batch)
    return view


def attach_review_hit(db, event_id, activity_id, hit_id):
    """Complete exact scheduled provenance when the watcher commits after propose."""
    if _table_exists(db, "improvement_batches"):
        db.execute(
            """UPDATE improvement_batches SET watch_hit_id=? WHERE main_event_id=?
               AND trigger_kind='scheduled' AND activity_event_id=? AND watch_hit_id IS NULL""",
            (hit_id, event_id, activity_id),
        )


def _event_batch(db, event_id):
    if event_id and _table_exists(db, "improvement_batches"):
        return db.execute(
            "SELECT * FROM improvement_batches WHERE main_event_id=?", (event_id,)
        ).fetchone()
    return None


def has_review_batch(db, event_id):
    return _event_batch(db, event_id) is not None


def check_review_message(db, event, text, has_attachments):
    """Only the exact metadata-only receipt may leave a batch turn by message()."""
    if event is None:
        return
    batch = _event_batch(db, event.id)
    if batch is None:
        if event.channel == "host":
            row = db.execute(
                "SELECT * FROM main_thread_events WHERE id=?", (event.id,)
            ).fetchone()
            if _scheduled_review(db, row):
                raise ImprovementError(
                    "review_message_refused", "no prepared review to deliver"
                )
        return
    expected = delivery_text(_batch_view(db, batch))
    if (
        batch["delivery_state"] != "pending"
        or not expected
        or text != expected
        or has_attachments
    ):
        raise ImprovementError(
            "review_message_refused", "send only the one stored review receipt"
        )


def finalize_event_batch(db, event_id, *, message_id=None):
    """Inside the main-thread write transaction, finalize exactly one event batch.

    An explicit message must already exist in that transaction. A terminal
    without one closes only this batch's inert revisions and frees their evidence.
    """
    batch = _event_batch(db, event_id)
    if batch is None:
        return
    if message_id is None:
        # Terminal replay of a successful outbox commit uses the same receipt.
        message_id = batch["delivery_message_id"]
    if (
        message_id is not None
        and db.execute(
            "SELECT 1 FROM main_thread_messages WHERE id=? AND event_id=?",
            (message_id, event_id),
        ).fetchone()
        is None
    ):
        raise ImprovementError(
            "invalid_state", "delivery message is not committed for this event"
        )
    state = (
        "sent"
        if message_id is not None
        else (
            "failed"
            if db.execute(
                "SELECT 1 FROM improvement_batch_items WHERE batch_id=?", (batch["id"],)
            ).fetchone()
            else "silent"
        )
    )
    if (batch["delivery_state"], batch["delivery_message_id"]) == (state, message_id):
        return
    if batch["delivery_state"] != "pending":
        raise ImprovementError("invalid_state", "batch delivery is already finalized")
    if state == "failed":
        _release_batch_evidence(db, batch["id"], _utc_now(None))
    db.execute(
        "UPDATE improvement_batches SET delivery_state=?, delivery_message_id=? WHERE id=?",
        (state, message_id, batch["id"]),
    )


def _set_proposal_outcome(db, pid, revision, from_state, outcome, at):
    """Settle a revision and reconcile its evidence in the caller's transaction."""
    updated = db.execute(
        """UPDATE improvement_proposals SET state=?, updated_at=?, terminal_at=?
           WHERE id=? AND current_revision=? AND state=?""",
        (
            outcome,
            at,
            at if outcome in TERMINAL_PROPOSAL_STATES else None,
            pid,
            revision,
            from_state,
        ),
    )
    if updated.rowcount != 1:
        raise ImprovementError(
            "invalid_state", "proposal state changed during completion"
        )
    if outcome == "applied":
        correction_state, terminal_at, blocking = "resolved", at, ACTIVE_PROPOSAL_STATES
    elif outcome in ("failed", "needs_revision"):
        correction_state, terminal_at, blocking = (
            "pending",
            None,
            EVIDENCE_BLOCKING_PROPOSAL_STATES,
        )
    else:
        return
    db.execute(
        f"""UPDATE improvement_corrections AS c SET state=?, terminal_at=?
            WHERE state='linked' AND id IN (SELECT correction_id FROM improvement_proposal_evidence
                WHERE proposal_id=? AND proposal_revision=?)
            AND {_no_blocking_evidence(blocking)}""",
        (correction_state, terminal_at, pid, revision),
    )


def _release_batch_evidence(db, batch_id, at):
    affected = db.execute(
        """SELECT p.id, p.current_revision, p.state
           FROM improvement_batch_items bi JOIN improvement_proposals p ON p.id=bi.proposal_id
           WHERE bi.batch_id=? AND bi.proposal_revision=p.current_revision
             AND p.state IN ('pending', 'blocked_engine_feature')""",
        (batch_id,),
    ).fetchall()
    for pid, rev, state in affected:
        _set_proposal_outcome(db, pid, rev, state, "failed", at)
        db.execute(
            """INSERT INTO improvement_transitions
                 (proposal_id, proposal_revision, actor, from_state, to_state, result, detail, created_at)
               VALUES (?, ?, 'system', ?, 'failed', 'failed',
                       'Review ended without a committed message; evidence returned to pending.', ?)""",
            (pid, rev, state, at),
        )


# ---- NM-265 S4: exact operator approval and memory-backed application ----


@dataclass(frozen=True, slots=True)
class _MemoryTargetPlan:
    """Validated mapping from a memory proposal revision to one zeta memory op."""

    operation: Literal["add", "update"]
    kind: str
    entry_id: str | None
    before_content: str | None
    content: str
    base_revision: str


@dataclass(frozen=True, slots=True)
class _LibraryTargetPlan:
    """Validated mapping from a skill/role proposal revision to one home write.

    `create` has no before document or base revision; `update` replaces the
    file whose exact bytes are `before_document` (revision `base_revision`).
    """

    operation: Literal["create", "update"]
    kind: Literal["skill", "role"]
    name: str
    before_document: str | None
    after_document: str
    base_revision: str | None
    after_revision: str


TargetPlan = _MemoryTargetPlan | _LibraryTargetPlan


@dataclass(frozen=True, slots=True)
class ApprovalClaim:
    """Committed `approved` claim awaiting pre-write checks and its zeta write."""

    proposal_db_id: int
    proposal_id: str
    revision: int
    target_kind: str
    target_name: str
    content_hash: str
    plan: TargetPlan
    operator_event_id: str
    audit_id: str | None
    approved_transition_id: int
    write_started_transition_id: int | None = None

    @property
    def expected_latest_transition_id(self) -> int:
        return (
            self.write_started_transition_id
            if self.write_started_transition_id is not None
            else self.approved_transition_id
        )

    @property
    def operation(self) -> str:
        return self.plan.operation

    @property
    def base_revision(self) -> str | None:
        return self.plan.base_revision

    @property
    def memory_kind(self) -> str | None:
        return self.plan.kind if isinstance(self.plan, _MemoryTargetPlan) else None

    @property
    def memory_target(self) -> str | None:
        return self.plan.entry_id if isinstance(self.plan, _MemoryTargetPlan) else None

    @property
    def before_content(self) -> str | None:
        return self.plan.before_content

    @property
    def content(self) -> str:
        return self.plan.content


@dataclass(frozen=True, slots=True)
class ApprovalOutcome:
    """Committed claim, idempotent replay, or a library claim whose earlier
    dispatch must be reconciled by a read before anything else."""

    claim: ApprovalClaim | None = None
    replay_receipt: dict[str, object] | None = None
    reconcile: ApprovalClaim | None = None


@dataclass(frozen=True, slots=True)
class _ApprovalRefusal:
    """Refusal whose terminal transition committed before it left SQLite."""

    code: str
    detail: str


@dataclass(frozen=True, slots=True)
class _ApplyOutcome:
    """Typed outcome of pre-write verification or zeta Serve memory write."""

    outcome: Literal["applied", "needs_revision", "blocked", "failed"]
    result: Literal["done", "stale", "failed", "unknown"]
    error_code: str | None = None
    detail: str = ""
    memory_id: str | None = None
    memory_revision: str | None = None
    target_revision_after: str | None = None
    reconcile_reason: str | None = None


def parse_approval_command(raw_text: object) -> tuple[str, int, str]:
    """Parse one exact standalone `approve IMP-<id> r<revision>` operator command.

    Only surrounding ASCII edge whitespace (` `, `\\t`, `\\r`, `\\n`) is trimmed,
    and matching is ASCII case-insensitive. Extra words, punctuation, quotes,
    internal whitespace changes, non-ASCII spaces/letters, reply prefixes, links,
    or second commands all fail closed.
    """
    if type(raw_text) is not str:
        raise ImprovementError(
            "approval_text_mismatch",
            "active message is not an exact standalone approval command",
        )
    trimmed = raw_text.strip(_ASCII_EDGE_WS)
    if not trimmed or not trimmed.isascii():
        raise ImprovementError(
            "approval_text_mismatch",
            "active message is not an exact standalone approval command",
        )
    lowered = trimmed.lower()
    match = _APPROVE_CMD_RE.fullmatch(lowered)
    if match is None:
        raise ImprovementError(
            "approval_text_mismatch",
            "active message is not an exact standalone approval command",
        )
    public_id = match.group(1).upper()
    revision = int(match.group(2))
    if lowered != f"approve {public_id} r{revision}".lower():
        raise ImprovementError(
            "approval_text_mismatch",
            "active message is not an exact standalone approval command",
        )
    return public_id, revision, lowered


def _normalize_memory_text(
    value: object, field: str, *, allow_blank: bool = False
) -> str:
    if type(value) is not str:
        raise ImprovementError("invalid_memory_target", f"{field} must be a string")
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    if not allow_blank and _document_is_blank(normalized):
        raise ImprovementError("content_blank", f"{field} cannot be blank")
    if len(normalized.encode("utf-8")) > MAX_MEMORY_CONTENT_BYTES:
        raise ImprovementError(
            "content_too_long",
            f"{field} exceeds {MAX_MEMORY_CONTENT_BYTES} UTF-8 bytes",
        )
    return normalized


def _validate_memory_revision(
    target_name: object,
    *,
    before_document: object,
    after_document: object,
    base_revision: object,
    diff: object,
) -> _MemoryTargetPlan:
    """Validate exact hash inputs, and derive the normalized zeta write plan."""
    before_document, after_document, _ = validate_revision_documents(
        before_document=before_document, after_document=after_document, diff=diff
    )
    if type(base_revision) is not str or not _MEMORY_REVISION_RE.fullmatch(
        base_revision
    ):
        raise ImprovementError(
            "invalid_memory_target",
            "memory proposal requires a 64-hex base_revision",
        )
    if (
        type(target_name) is not str
        or not 0 < len(target_name) <= MAX_TARGET_NAME_CHARS
    ):
        raise ImprovementError("invalid_memory_target", "invalid memory target_name")
    for field, value in (
        ("target_name", target_name),
        ("base_revision", base_revision),
    ):
        if _has_secret(value):
            raise ImprovementError(
                "secret_detected", f"{field} holds a secret-like or sensitive value"
            )
    content = _normalize_memory_text(after_document, "after_document")

    if target_name in MESSAGING_MEMORY_KINDS:
        if before_document is not None:
            raise ImprovementError(
                "invalid_memory_target",
                "add memory target must not include before_document",
            )
        return _MemoryTargetPlan(
            operation="add",
            kind=target_name,
            entry_id=None,
            before_content=None,
            content=content,
            base_revision=base_revision,
        )

    parts = target_name.split(":")
    if len(parts) == 2 and parts[0] in MESSAGING_MEMORY_KINDS:
        kind, entry_id = parts
        if not _MEMORY_ENTRY_ID_RE.fullmatch(entry_id):
            raise ImprovementError(
                "invalid_memory_target", "invalid memory entry target id"
            )
        if before_document is None:
            raise ImprovementError(
                "invalid_memory_target",
                "update memory target requires before_document",
            )
        before_content = _normalize_memory_text(
            before_document, "before_document", allow_blank=True
        )
        return _MemoryTargetPlan(
            operation="update",
            kind=kind,
            entry_id=entry_id,
            before_content=before_content,
            content=content,
            base_revision=base_revision,
        )

    raise ImprovementError(
        "invalid_memory_target",
        "memory target_name must be a messaging kind or <kind>:<entry_id>",
    )


# NM-265 S6: `prompt` is the learned part of the home AGENTS.md, one fixed
# target that the library seam serves like an item (`zeta_instructions`).
PROMPT_KIND = "prompt"
PROMPT_TARGET = "home_instructions"
LIBRARY_KINDS = ("skill", "role", PROMPT_KIND)
# When an applied library change takes effect, shown in the receipt: a skill at
# the resident session's next turn, a role brief only for child runs started
# later, the prompt once the idle resident refreshes it (an activation receipt
# then records `resident_active`, or `restart_needed`).
ACTIVATION = {
    "skill": "next_turn",
    "role": "future_child_runs",
    PROMPT_KIND: "resident_after_idle_refresh",
}
ACTIVE_SCOPE = "resident_active"
RESTART_SCOPE = "restart_needed"
APPROVABLE_KINDS = ("memory", *LIBRARY_KINDS)
_LIBRARY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", re.ASCII)


def _validate_library_revision(
    target_kind: object,
    target_name: object,
    *,
    before_document: object,
    after_document: object,
    base_revision: object,
    diff: object,
) -> _LibraryTargetPlan:
    """Validate a skill/role revision and derive its one home write.

    The name is a zeta resource name, never a path. An update's base revision
    is the SHA-256 of the exact before bytes, so the restore revision of a
    rollback is known before any write.
    """
    from .zeta_library import revision_of

    before, after, _ = validate_revision_documents(
        before_document=before_document, after_document=after_document, diff=diff
    )
    if target_kind not in LIBRARY_KINDS:
        raise ImprovementError("invalid_library_target", "not a library target")
    if (
        type(target_name) is not str
        or not _LIBRARY_NAME_RE.fullmatch(target_name)
        or ".." in target_name
    ):
        raise ImprovementError("invalid_library_target", "invalid library target_name")
    if after is None or _document_is_blank(after):
        raise ImprovementError("invalid_library_target", "after_document is required")
    if target_kind == PROMPT_KIND:
        _validate_prompt_documents(target_name, before, after)
    if before is None:
        if base_revision is not None:
            raise ImprovementError(
                "invalid_library_target",
                "a new skill or role brief must not name a base_revision",
            )
        operation = "create"
    else:
        if (
            type(base_revision) is not str
            or not _MEMORY_REVISION_RE.fullmatch(base_revision)
            or base_revision != revision_of(before)
        ):
            raise ImprovementError(
                "invalid_library_target",
                "base_revision must be the revision of before_document",
            )
        if before == after:
            raise ImprovementError(
                "invalid_library_target", "after_document makes no change"
            )
        operation = "update"
    return _LibraryTargetPlan(
        operation=operation,
        kind=target_kind,
        name=target_name,
        before_document=before,
        after_document=after,
        base_revision=base_revision,
        after_revision=revision_of(after),
    )


def _validate_prompt_documents(target_name, before, after) -> None:
    """A prompt proposal changes only the learned part: the fixed target, and
    documents that can never impersonate or replace a base section."""
    from nm_core.agent import OverlayError, check_learned

    if target_name != PROMPT_TARGET:
        raise ImprovementError(
            "invalid_library_target", f"a prompt target_name is {PROMPT_TARGET}"
        )
    try:
        for document in (before or "", after):
            check_learned(document)
    except OverlayError as exc:
        if exc.code == "malformed":
            # Stored bytes are the written bytes: the plan's after_revision
            # must name exactly what lands in the file.
            raise ImprovementError(
                "invalid_library_target",
                "the learned text must end in exactly one newline",
            ) from None
        raise ImprovementError(
            "protected_rules", "prompt change would touch protected rules"
        ) from None


def _validate_plan(rev) -> TargetPlan:
    """The write plan of one stored revision, by target kind."""
    if rev["target_kind"] == "memory":
        return _validate_memory_revision(
            rev["target_name"],
            before_document=rev["before_document"],
            after_document=rev["after_document"],
            base_revision=rev["base_revision"],
            diff=rev["diff"],
        )
    return _validate_library_revision(
        rev["target_kind"],
        rev["target_name"],
        before_document=rev["before_document"],
        after_document=rev["after_document"],
        base_revision=rev["base_revision"],
        diff=rev["diff"],
    )


def _validate_audit_id(audit_id: object) -> str | None:
    if audit_id is None:
        return None
    if type(audit_id) is not str or not 1 <= len(audit_id) <= 128:
        raise ImprovementError("invalid_params", "invalid audit_id")
    if not audit_id.isascii() or _has_secret(audit_id):
        raise ImprovementError("invalid_params", "invalid audit_id")
    return audit_id


def _approval_target_kind(active_event) -> str | None:
    """Read only: the stored target kind the active event's command names, or
    None. The approval itself verifies everything again in its transaction."""
    try:
        event_id = _event_id(active_event)
        with closing(connect("agent")) as db:
            if not _table_exists(db, "main_thread_events"):
                return None
            row = db.execute(
                "SELECT text FROM main_thread_events WHERE id=?", (event_id,)
            ).fetchone()
            if row is None:
                return None
            public_id, revision, _ = parse_approval_command(row["text"])
            kind = db.execute(
                """SELECT r.target_kind FROM improvement_proposal_revisions r
                   JOIN improvement_proposals p ON p.id = r.proposal_id
                   WHERE p.public_id=? AND r.revision=?""",
                (public_id, revision),
            ).fetchone()
    except ImprovementError, sqlite3.Error:
        return None
    return kind["target_kind"] if kind else None


def _verify_operator_approval_event(
    db,
    active_event: ActiveEvent | Delivery | None,
    *,
    parse: Callable[[object], tuple[str, int, str]] = parse_approval_command,
) -> tuple[str, str, str, int, str]:
    """Verify the stored active event is a standalone operator command."""
    from .main_thread import Delivery

    event_id = _event_id(active_event)
    try:
        row = db.execute(
            """SELECT id, channel, external_message_id, state, text
               FROM main_thread_events WHERE id=?""",
            (event_id,),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc) != "no such table: main_thread_events":
            raise
        row = None
    if row is None or row["state"] not in ACTIVE_EVENT_STATES:
        raise ImprovementError("no_active_event", "active event is no longer running")
    channel = row["channel"]
    if channel not in OPERATOR_CHANNELS:
        raise ImprovementError(
            "not_operator_event",
            "only an active web or iMessage event can approve an improvement proposal",
        )
    ext_id = row["external_message_id"] or ""
    if isinstance(ext_id, str) and ext_id.startswith(_TAPBACK_EVENT_PREFIX):
        raise ImprovementError(
            "approval_text_mismatch",
            "tapback events cannot approve a proposal; send one standalone command",
        )
    if isinstance(active_event, Delivery) and active_event.joined:
        raise ImprovementError(
            "joined_event_refused",
            "joined iMessages cannot approve a proposal; send one standalone command",
        )
    if _table_exists(db, "main_thread_joins"):
        joined = db.execute(
            "SELECT 1 FROM main_thread_joins WHERE head_id=? OR event_id=? LIMIT 1",
            (event_id, event_id),
        ).fetchone()
        if joined is not None:
            raise ImprovementError(
                "joined_event_refused",
                "joined iMessages cannot approve a proposal; send one standalone command",
            )

    public_id, revision, lowered_cmd = parse(row["text"])
    return event_id, channel, public_id, revision, lowered_cmd


def _approval_receipt(
    *,
    proposal_id: str,
    revision: int,
    state: str,
    target_kind: str,
    target_name: str,
    operation: str,
    memory_kind: str,
    memory_id: str | None,
    memory_revision: str | None,
    target_revision_before: str | None,
    target_revision_after: str | None,
    operator_event_id: str | None,
    audit_id: str | None,
    transition_id: int,
    activation_scope: str | None,
    already_applied: bool,
) -> dict[str, object]:
    """Compact metadata-only receipt; never includes documents, diffs, or body text."""
    return {
        "proposal_id": proposal_id,
        "revision": revision,
        "state": state,
        "target_kind": target_kind,
        "target_name": target_name,
        "operation": operation,
        "memory_kind": memory_kind,
        "memory_id": memory_id,
        "memory_revision": memory_revision,
        "target_revision_before": target_revision_before,
        "target_revision_after": target_revision_after,
        "operator_event_id": operator_event_id,
        "audit_id": audit_id,
        "transition_id": transition_id,
        "activation_scope": activation_scope,
        "already_applied": already_applied,
    }


def proposal_activity_event(
    *,
    proposal_id: str,
    revision: int,
    transition_id: int,
    target_kind: str,
    target_name: str,
    state: str,
    result: str,
    occurred_at: str,
    operator_event_id: str | None = None,
    audit_id: str | None = None,
    memory_id: str | None = None,
    memory_revision: str | None = None,
    target_revision: str | None = None,
    activation: str | None = None,
) -> dict[str, object]:
    """Project one proposal lifecycle transition into strict metadata-only activity.

    `activation` (prompt only) is `pending`, `active`, or `failed`."""
    if type(proposal_id) is not str or not _PROPOSAL_ID_RE.fullmatch(proposal_id):
        raise ImprovementError("invalid_params", "invalid proposal id")
    if type(revision) is not int or revision < 1:
        raise ImprovementError("invalid_params", "invalid proposal revision")
    if type(transition_id) is not int or transition_id < 1:
        raise ImprovementError("invalid_params", "invalid transition id")
    if type(target_kind) is not str or target_kind not in TARGET_KINDS:
        raise ImprovementError("invalid_params", "invalid proposal target_kind")
    if type(state) is not str or state not in PROPOSAL_STATES:
        raise ImprovementError("invalid_params", "invalid proposal state")
    if type(result) is not str or result not in TRANSITION_RESULTS:
        raise ImprovementError("invalid_params", "invalid transition result")
    safe_target_name = _normalize_line(
        target_name, "target_name", MAX_TARGET_NAME_CHARS
    )
    iso_at = _parse_iso_utc(occurred_at, "occurred_at")
    kind = {
        "applied": "improvement_applied",
        "rolled_back": "improvement_rolled_back",
    }.get(state, "improvement_failed")
    title = (
        f"improvement {proposal_id} r{revision} applied ({target_kind})"
        if state == "applied"
        else f"improvement {proposal_id} r{revision} {state.replace('_', ' ')} ({target_kind})"
    )
    external_id = f"{kind}:{proposal_id}:r{revision}:{transition_id}"
    extra: dict[str, str | int | bool | None] = {
        "proposal_id": proposal_id,
        "proposal_revision": revision,
        "transition_id": transition_id,
        "target_kind": target_kind,
        "target_name": safe_target_name,
        "state": state,
        "result": result,
        "operator_event_id": operator_event_id,
        "audit_id": audit_id,
        "memory_id": memory_id,
        "memory_revision": memory_revision,
    }
    if target_revision is not None:
        if type(target_revision) is not str or not _MEMORY_REVISION_RE.fullmatch(
            target_revision
        ):
            raise ImprovementError("invalid_params", "invalid target revision")
        extra["target_revision"] = target_revision
    if activation is not None:
        if activation not in ("pending", "active", "failed"):
            raise ImprovementError("invalid_params", "invalid activation")
        extra["activation"] = activation
    encoded_extra = json.dumps(extra, separators=(",", ":"), allow_nan=False)
    if len(encoded_extra.encode("utf-8")) > MAX_ACTIVITY_EXTRA_BYTES:
        raise ImprovementError(
            "field_too_large", "activity lifecycle metadata exceeds allowed size"
        )
    check_texts = [title, external_id, encoded_extra] + [
        value for value in extra.values() if isinstance(value, str)
    ]
    if any(_has_secret(text) for text in check_texts):
        raise ImprovementError(
            "secret_detected", "activity lifecycle metadata holds a secret-like value"
        )
    return {
        "source": "agent",
        "kind": kind,
        "title": title,
        "occurred_at": iso_at,
        "external_id": external_id,
        "extra": extra,
    }


def _reconcile_detail(
    claim: ApprovalClaim,
    *,
    reason: str,
    after_rev: str | None = None,
) -> str:
    """Fixed metadata-only reconciliation note; never includes documents or body text."""
    after_tag = after_rev[:12] if after_rev else "unknown"
    base_tag = claim.base_revision[:12] if claim.base_revision else "none"
    target = claim.target_name[:96]
    where = "memory" if claim.target_kind == "memory" else "the library item"
    return (
        f"reconcile: op={claim.operation} target={target} "
        f"base={base_tag} after={after_tag} "
        f"reason={reason}; inspect {where} before reconciling."
    )


def _event_is_active(db, event_id: str) -> bool:
    if not _table_exists(db, "main_thread_events"):
        return False
    row = db.execute(
        "SELECT state FROM main_thread_events WHERE id=?",
        (event_id,),
    ).fetchone()
    return row is not None and row["state"] in ACTIVE_EVENT_STATES


def _has_unknown_blocked(db, proposal_db_id: int, revision: int) -> bool:
    return (
        db.execute(
            """SELECT 1 FROM improvement_transitions
               WHERE proposal_id=? AND proposal_revision=?
                 AND to_state='blocked' AND result='unknown'
               LIMIT 1""",
            (proposal_db_id, revision),
        ).fetchone()
        is not None
    )


def _is_pre_write_interrupted_approved(
    db, latest, *, event_id: str, has_unknown_blocked: bool
) -> bool:
    """True iff `approved` is proven interrupted BEFORE write-started barrier committed."""
    if has_unknown_blocked or latest is None:
        return False
    prev_ev = latest["operator_event_id"]
    if (
        latest["actor"] != "operator"
        or latest["from_state"] not in ("pending", "blocked")
        or latest["to_state"] != "approved"
        or latest["result"] != "done"
        or type(prev_ev) is not str
        or not prev_ev
        or prev_ev == event_id
    ):
        return False
    return not _event_is_active(db, prev_ev)


def _is_retryable_blocked(latest, *, has_unknown_blocked: bool) -> bool:
    """True iff `blocked` came from a deterministic pre-write refusal (`result=failed`)."""
    if has_unknown_blocked or latest is None:
        return False
    prev_ev = latest["operator_event_id"]
    return (
        # `blocked -> blocked`: a library read found no effect of an unknown write.
        latest["from_state"] in ("approved", "blocked")
        and latest["to_state"] == "blocked"
        and latest["actor"] == "system"
        and latest["result"] == "failed"
        and type(prev_ev) is str
        and bool(prev_ev)
    )


def _latest_transition(db, proposal_db_id: int, revision: int):
    return db.execute(
        """SELECT * FROM improvement_transitions
           WHERE proposal_id=? AND proposal_revision=?
           ORDER BY id DESC LIMIT 1""",
        (proposal_db_id, revision),
    ).fetchone()


def _is_write_started(latest) -> bool:
    """True iff `latest` is the write-started barrier of an approval."""
    return (
        latest is not None
        and latest["actor"] == "system"
        and latest["from_state"] == "approved"
        and latest["to_state"] == "approved"
        and latest["result"] == "unknown"
    )


def _applied_receipt(db, prop, rev, plan: TargetPlan) -> dict[str, object]:
    """The original terminal receipt of an applied revision (no writes)."""
    applied_row = db.execute(
        """SELECT * FROM improvement_transitions
           WHERE proposal_id=? AND proposal_revision=?
             AND to_state='applied' AND result='done' AND from_state != 'applied'
           ORDER BY id ASC LIMIT 1""",
        (prop["id"], rev["revision"]),
    ).fetchone()
    if applied_row is None or (
        not applied_row["target_revision_after"]
        if isinstance(plan, _LibraryTargetPlan)
        else not applied_row["memory_id"] or not applied_row["memory_revision"]
    ):
        raise ImprovementError(
            "invalid_state", "applied proposal is missing its apply receipt"
        )
    return _approval_receipt(
        proposal_id=prop["public_id"],
        revision=rev["revision"],
        state="applied",
        target_kind=rev["target_kind"],
        target_name=rev["target_name"],
        operation=plan.operation,
        memory_kind=plan.kind if isinstance(plan, _MemoryTargetPlan) else None,
        memory_id=applied_row["memory_id"],
        memory_revision=applied_row["memory_revision"],
        target_revision_before=applied_row["target_revision_before"],
        target_revision_after=applied_row["target_revision_after"],
        operator_event_id=applied_row["operator_event_id"],
        audit_id=applied_row["audit_id"],
        transition_id=applied_row["id"],
        activation_scope=applied_row["activation_scope"],
        already_applied=True,
    )


def begin_approval(
    active_event: ActiveEvent | Delivery | None,
    *,
    audit_id: str | None = None,
    at: datetime | None = None,
) -> ApprovalOutcome | _ApprovalRefusal:
    """Phase 1 (atomic SQLite): verify exact operator approval and claim `approved`.

    One state machine for memory, skill, and role proposals:

    - `pending -> approved` claims the current proposal revision.
    - `blocked (result=failed)` is retryable ONLY on a fresh exact operator event
      (`blocked -> approved`), re-verifying the live target before apply.
    - Interrupted `approved` is recoverable ONLY if definitively before the
      write-started barrier and triggered by a fresh exact operator event after the
      prior event is inactive (`approved -> blocked (failed)` + `blocked -> approved`).
    - Memory: `blocked (result=unknown)` and write-started `approved` fail closed
      with `outcome_unknown` and perform zero writes.
    - Skill/role: the same states return `reconcile`: the caller reads the live
      target and settles from what it finds; it never replays the write.
    - Already-`applied` current revision returns the original terminal receipt
      idempotently (`already_applied=True`) with zero DB writes.
    """
    clean_audit_id = _validate_audit_id(audit_id)
    now = _utc_now(at)
    with closing(connect("agent")) as db, transaction(db, write=True):
        _ensure_schema(db)
        event_id, _channel, public_id, parsed_rev, lowered_cmd = (
            _verify_operator_approval_event(db, active_event)
        )
        prop = db.execute(
            "SELECT * FROM improvement_proposals WHERE public_id=?",
            (public_id,),
        ).fetchone()
        if prop is None:
            raise ImprovementError("not_found", "improvement proposal not found")
        if parsed_rev != prop["current_revision"]:
            raise ImprovementError(
                "stale_revision",
                "proposal revision is stale; review the current revision before approving",
            )
        rev = db.execute(
            """SELECT * FROM improvement_proposal_revisions
               WHERE proposal_id=? AND revision=?""",
            (prop["id"], parsed_rev),
        ).fetchone()
        if rev is None:
            raise ImprovementError("not_found", "proposal revision not found")
        target_kind = rev["target_kind"]
        if target_kind not in APPROVABLE_KINDS:
            raise ImprovementError(
                "unsupported_target_kind",
                "only memory, skill, role, and prompt proposals can be approved",
            )
        library = target_kind in LIBRARY_KINDS
        stored_cmd = rev["approval_command"]
        expected_cmd = f"approve {public_id} r{parsed_rev}"
        if (
            type(stored_cmd) is not str
            or not stored_cmd.isascii()
            or stored_cmd != expected_cmd
            or lowered_cmd != stored_cmd.lower()
        ):
            raise ImprovementError(
                "approval_text_mismatch",
                "stored approval command does not match this proposal revision",
            )
        state = prop["state"]
        # A library claim settles an unknown dispatch by a read, so only its
        # latest transition counts; memory keeps any unknown as final.
        unknown_blocked = not library and _has_unknown_blocked(
            db, prop["id"], parsed_rev
        )
        latest = _latest_transition(db, prop["id"], parsed_rev)
        reconcile = False

        if state == "approved":
            if (
                library
                and _is_write_started(latest)
                and latest["operator_event_id"] != event_id
                and not _event_is_active(db, latest["operator_event_id"])
            ):
                reconcile = True
            elif not _is_pre_write_interrupted_approved(
                db,
                latest,
                event_id=event_id,
                has_unknown_blocked=unknown_blocked,
            ):
                raise ImprovementError(
                    "outcome_unknown",
                    "apply is already in progress or its outcome is unknown; inspect improvement.get and the target",
                )
            from_state = "blocked"
            expected_db_state = "approved"
            approve_detail = "Exact operator approval command verified (retry after pre-write interruption)."
        elif state == "blocked":
            if unknown_blocked or (
                latest is not None and latest["result"] == "unknown"
            ):
                if not library:
                    raise ImprovementError(
                        "outcome_unknown",
                        "prior memory apply outcome is unknown; inspect improvement.get and memory",
                    )
                reconcile = True
            elif not _is_retryable_blocked(latest, has_unknown_blocked=unknown_blocked):
                raise ImprovementError(
                    "invalid_state",
                    "proposal is blocked and must be verified or revised before approval",
                )
            elif latest["operator_event_id"] == event_id:
                raise ImprovementError(
                    "invalid_state",
                    "proposal is blocked; send a fresh exact operator approval command to retry",
                )
            from_state = "blocked"
            expected_db_state = "blocked"
            approve_detail = "Exact operator approval command verified (retry after pre-write block)."
        elif state == "needs_revision":
            raise ImprovementError(
                "conflict",
                "proposal needs revision before it can be approved; review a new revision",
            )
        elif state not in ("pending", "applied"):
            raise ImprovementError("invalid_state", "proposal is not pending approval")
        else:
            from_state = "pending"
            expected_db_state = "pending"
            approve_detail = "Exact operator approval command verified."

        try:
            plan = _validate_plan(rev)
            expected_hash = compute_content_hash(
                target_kind=target_kind,
                target_name=rev["target_name"],
                base_revision=rev["base_revision"],
                before_document=rev["before_document"],
                after_document=rev["after_document"],
                diff=rev["diff"],
            )
            stored_hash = rev["content_hash"]
            if (
                type(stored_hash) is not str
                or not stored_hash.isascii()
                or not secrets.compare_digest(stored_hash, expected_hash)
            ):
                raise ImprovementError(
                    "content_hash_mismatch",
                    "proposal content hash does not match stored revision documents",
                )
        except ImprovementError as exc:
            if state != "pending":
                raise
            _set_proposal_outcome(db, prop["id"], parsed_rev, "pending", "failed", now)
            db.execute(
                """INSERT INTO improvement_transitions (
                    proposal_id, proposal_revision, actor, operator_event_id,
                    from_state, to_state, audit_id, result, detail, created_at
                ) VALUES (?, ?, 'system', ?, 'pending', 'failed', ?, 'failed', ?, ?)""",
                (
                    prop["id"],
                    parsed_rev,
                    event_id,
                    clean_audit_id,
                    f"Stored {target_kind} proposal content failed validation.",
                    now,
                ),
            )
            # Commit the terminal transition before reporting the refusal to the caller.
            return _ApprovalRefusal(exc.code, str(exc))

        if state == "applied":
            return ApprovalOutcome(replay_receipt=_applied_receipt(db, prop, rev, plan))

        def claim(approved_id: int, started_id: int | None = None) -> ApprovalClaim:
            return ApprovalClaim(
                proposal_db_id=prop["id"],
                proposal_id=public_id,
                revision=parsed_rev,
                target_kind=target_kind,
                target_name=rev["target_name"],
                content_hash=expected_hash,
                plan=plan,
                operator_event_id=event_id,
                audit_id=clean_audit_id,
                approved_transition_id=approved_id,
                write_started_transition_id=started_id,
            )

        if reconcile:
            # The earlier dispatch may or may not have written: read first.
            return ApprovalOutcome(reconcile=claim(latest["id"], latest["id"]))

        if state == "approved":
            db.execute(
                """INSERT INTO improvement_transitions (
                    proposal_id, proposal_revision, actor, operator_event_id,
                    from_state, to_state, target_revision_before, audit_id,
                    result, detail, created_at
                ) VALUES (?, ?, 'system', ?, 'approved', 'blocked', ?, ?, 'failed', ?, ?)""",
                (
                    prop["id"],
                    parsed_rev,
                    latest["operator_event_id"],
                    plan.base_revision,
                    latest["audit_id"],
                    "Prior approval interrupted before the write started.",
                    now,
                ),
            )

        approved_cur = db.execute(
            """INSERT INTO improvement_transitions (
                proposal_id, proposal_revision, actor, operator_event_id,
                from_state, to_state, target_revision_before, audit_id,
                result, detail, created_at
            ) VALUES (?, ?, 'operator', ?, ?, 'approved', ?, ?, 'done', ?, ?)""",
            (
                prop["id"],
                parsed_rev,
                event_id,
                from_state,
                plan.base_revision,
                clean_audit_id,
                approve_detail,
                now,
            ),
        )
        updated = db.execute(
            """UPDATE improvement_proposals
               SET state='approved', updated_at=?, terminal_at=NULL
               WHERE id=? AND current_revision=? AND state=?""",
            (now, prop["id"], parsed_rev, expected_db_state),
        )
        if updated.rowcount != 1:
            raise ImprovementError("conflict", "proposal state changed during approval")
        return ApprovalOutcome(claim=claim(approved_cur.lastrowid))


def mark_write_started(
    claim: ApprovalClaim, *, at: datetime | None = None
) -> ApprovalClaim:
    """Phase 2B (atomic SQLite): verify `approved` ownership and log write-started barrier.

    Commits an append-only `approved -> approved (actor='system', result='unknown')`
    transition immediately before `Memory.change(...)`. Any crash or cancellation
    after this barrier leaves an explicit write-started fact so restart never
    silently replays an unknown external write.
    """
    now = _utc_now(at)
    with closing(connect("agent")) as db, transaction(db, write=True):
        _ensure_schema(db)
        row = db.execute(
            """SELECT p.current_revision, p.state, r.content_hash
               FROM improvement_proposals p
               JOIN improvement_proposal_revisions r
                 ON r.proposal_id=p.id AND r.revision=p.current_revision
               WHERE p.id=?""",
            (claim.proposal_db_id,),
        ).fetchone()
        latest = db.execute(
            """SELECT id FROM improvement_transitions
               WHERE proposal_id=? AND proposal_revision=?
               ORDER BY id DESC LIMIT 1""",
            (claim.proposal_db_id, claim.revision),
        ).fetchone()
        if (
            row is None
            or row["state"] != "approved"
            or row["current_revision"] != claim.revision
            or not secrets.compare_digest(row["content_hash"], claim.content_hash)
            or latest is None
            or latest["id"] != claim.approved_transition_id
        ):
            raise ImprovementError(
                "conflict",
                "proposal state or revision changed before memory write",
            )
        started_cur = db.execute(
            """INSERT INTO improvement_transitions (
                proposal_id, proposal_revision, actor, operator_event_id,
                from_state, to_state, target_revision_before, audit_id,
                result, detail, created_at
            ) VALUES (?, ?, 'system', ?, 'approved', 'approved', ?, ?, 'unknown', ?, ?)""",
            (
                claim.proposal_db_id,
                claim.revision,
                claim.operator_event_id,
                claim.base_revision,
                claim.audit_id,
                f"Dispatched {claim.target_kind} CAS write to zeta serve; outcome pending.",
                now,
            ),
        )
        return replace(claim, write_started_transition_id=started_cur.lastrowid)


def finish_approval(
    claim: ApprovalClaim,
    *,
    outcome: Literal["applied", "needs_revision", "blocked", "failed"],
    result: Literal["done", "stale", "failed", "unknown"],
    memory_id: str | None = None,
    memory_revision: str | None = None,
    target_revision_after: str | None = None,
    detail: str = "",
    at: datetime | None = None,
) -> tuple[dict[str, object], dict[str, object]]:
    """Phase 3 (atomic SQLite): transition `approved -> outcome` and project activity.

    - `applied` requires `result='done'`, a valid `memory_id`, aligned
      `memory_revision == target_revision_after`, and matching target on updates.
    - `needs_revision` and `failed` return linked corrections to `pending` when no
      other blocking active proposal references them.
    - Identical replay of an already-recorded outcome is idempotent; conflicting
      replay is refused with `invalid_state`.
    """
    if outcome not in ("applied", "needs_revision", "blocked", "failed"):
        raise ImprovementError("invalid_params", "unsupported memory apply outcome")
    if result not in ("done", "stale", "failed", "unknown"):
        raise ImprovementError("invalid_params", "unsupported transition result")
    if memory_id is not None and (
        type(memory_id) is not str or not _MEMORY_ENTRY_ID_RE.fullmatch(memory_id)
    ):
        raise ImprovementError("invalid_params", "invalid memory_id")
    if memory_revision is not None and (
        type(memory_revision) is not str
        or not _MEMORY_REVISION_RE.fullmatch(memory_revision)
    ):
        raise ImprovementError("invalid_params", "invalid memory_revision")
    if target_revision_after is not None and (
        type(target_revision_after) is not str
        or not _MEMORY_REVISION_RE.fullmatch(target_revision_after)
    ):
        raise ImprovementError("invalid_params", "invalid target_revision_after")
    library = isinstance(claim.plan, _LibraryTargetPlan)
    if outcome == "applied" and library:
        # The installed revision must be the hash of the exact approved bytes.
        if (
            result != "done"
            or memory_id is not None
            or memory_revision is not None
            or target_revision_after != claim.plan.after_revision
        ):
            raise ImprovementError(
                "invalid_params",
                "applied library outcome requires done result and the revision of the approved document",
            )
    elif outcome == "applied":
        if (
            result != "done"
            or memory_id is None
            or memory_revision is None
            or target_revision_after is None
            or memory_revision != target_revision_after
            or (claim.operation == "update" and memory_id != claim.memory_target)
        ):
            raise ImprovementError(
                "invalid_params",
                "applied memory outcome requires done result, valid memory_id, and aligned memory_revision",
            )
    else:
        if memory_id is not None:
            raise ImprovementError(
                "invalid_params", "non-applied memory outcome must not record memory_id"
            )
        if outcome == "needs_revision" and result != "stale":
            raise ImprovementError(
                "invalid_params", "needs_revision outcome requires stale result"
            )
        if outcome == "failed" and result != "failed":
            raise ImprovementError(
                "invalid_params", "failed outcome requires failed result"
            )
        if outcome == "blocked" and result not in ("failed", "unknown"):
            raise ImprovementError(
                "invalid_params", "blocked outcome requires failed or unknown result"
            )

    safe_detail = _normalize_optional_text(detail, "detail", 300)
    now = _utc_now(at)
    activation_scope = (
        (ACTIVATION[claim.target_kind] if library else "next_turn")
        if outcome == "applied"
        else None
    )
    activation = (
        "pending" if claim.target_kind == PROMPT_KIND and outcome == "applied" else None
    )

    with closing(connect("agent")) as db, transaction(db, write=True):
        _ensure_schema(db)
        prop = db.execute(
            "SELECT * FROM improvement_proposals WHERE id=?",
            (claim.proposal_db_id,),
        ).fetchone()
        if prop is None or prop["current_revision"] != claim.revision:
            raise ImprovementError(
                "invalid_state", "proposal revision changed before apply finished"
            )
        latest = db.execute(
            """SELECT * FROM improvement_transitions
               WHERE proposal_id=? AND proposal_revision=?
               ORDER BY id DESC LIMIT 1""",
            (claim.proposal_db_id, claim.revision),
        ).fetchone()
        # A library claim settles a `blocked (unknown)` dispatch from `blocked`.
        from_state = prop["state"]
        in_flight = (
            from_state in (("approved", "blocked") if library else ("approved",))
            and latest is not None
            and latest["id"] == claim.expected_latest_transition_id
        )
        if not in_flight:
            if (
                latest is not None
                and prop["state"] == outcome
                and latest["to_state"] == outcome
                and latest["result"] == result
                and latest["operator_event_id"] == claim.operator_event_id
                and latest["memory_id"] == memory_id
                and latest["memory_revision"] == memory_revision
                and latest["target_revision_after"] == target_revision_after
            ):
                receipt = _approval_receipt(
                    proposal_id=claim.proposal_id,
                    revision=claim.revision,
                    state=outcome,
                    target_kind=claim.target_kind,
                    target_name=claim.target_name,
                    operation=claim.operation,
                    memory_kind=claim.memory_kind,
                    memory_id=latest["memory_id"],
                    memory_revision=latest["memory_revision"],
                    target_revision_before=latest["target_revision_before"],
                    target_revision_after=latest["target_revision_after"],
                    operator_event_id=latest["operator_event_id"],
                    audit_id=latest["audit_id"],
                    transition_id=latest["id"],
                    activation_scope=latest["activation_scope"],
                    already_applied=(outcome == "applied"),
                )
                activity = proposal_activity_event(
                    proposal_id=claim.proposal_id,
                    revision=claim.revision,
                    transition_id=latest["id"],
                    target_kind=claim.target_kind,
                    target_name=claim.target_name,
                    state=outcome,
                    result=result,
                    occurred_at=latest["created_at"],
                    operator_event_id=latest["operator_event_id"],
                    audit_id=latest["audit_id"],
                    memory_id=latest["memory_id"],
                    memory_revision=latest["memory_revision"],
                    target_revision=(
                        latest["target_revision_after"] if library else None
                    ),
                    activation=activation,
                )
                return receipt, activity
            if prop["state"] == "approved":
                raise ImprovementError(
                    "invalid_state",
                    "proposal approval claim is no longer the active in-flight claim",
                )
            raise ImprovementError(
                "invalid_state", "conflicting proposal completion replay"
            )

        cur = db.execute(
            """INSERT INTO improvement_transitions (
                proposal_id, proposal_revision, actor, operator_event_id,
                from_state, to_state, target_revision_before, target_revision_after,
                memory_id, memory_revision, activation_scope, audit_id,
                result, detail, created_at
            ) VALUES (?, ?, 'system', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                claim.proposal_db_id,
                claim.revision,
                claim.operator_event_id,
                from_state,
                outcome,
                claim.base_revision,
                target_revision_after,
                memory_id,
                memory_revision,
                activation_scope,
                claim.audit_id,
                result,
                safe_detail,
                now,
            ),
        )
        transition_id = cur.lastrowid
        _set_proposal_outcome(
            db, claim.proposal_db_id, claim.revision, from_state, outcome, now
        )

        receipt = _approval_receipt(
            proposal_id=claim.proposal_id,
            revision=claim.revision,
            state=outcome,
            target_kind=claim.target_kind,
            target_name=claim.target_name,
            operation=claim.operation,
            memory_kind=claim.memory_kind,
            memory_id=memory_id,
            memory_revision=memory_revision,
            target_revision_before=claim.base_revision,
            target_revision_after=target_revision_after,
            operator_event_id=claim.operator_event_id,
            audit_id=claim.audit_id,
            transition_id=transition_id,
            activation_scope=activation_scope,
            already_applied=False,
        )
        activity = proposal_activity_event(
            proposal_id=claim.proposal_id,
            revision=claim.revision,
            transition_id=transition_id,
            target_kind=claim.target_kind,
            target_name=claim.target_name,
            state=outcome,
            result=result,
            occurred_at=now,
            operator_event_id=claim.operator_event_id,
            audit_id=claim.audit_id,
            memory_id=memory_id,
            memory_revision=memory_revision,
            target_revision=target_revision_after if library else None,
            activation=activation,
        )
        return receipt, activity


async def _emit_activity_off_loop(
    emit_activity: Callable[[dict[str, object]], object] | None,
    payload: dict[str, object] | None,
) -> None:
    if emit_activity is None or payload is None:
        return
    try:
        await asyncio.to_thread(emit_activity, payload)
    except Exception as exc:  # noqa: BLE001 - activity failure never drops committed state
        _LOG.warning(
            "improvement lifecycle activity emit skipped: %s", type(exc).__name__
        )


async def _verify_live_memory_target(
    claim: ApprovalClaim, memory_client
) -> _ApplyOutcome | None:
    """Single pre-write live target/base verifier while proposal is `approved`.

    Returns `None` when the live memory project and entry match `claim` exactly,
    or a typed `_ApplyOutcome` (`needs_revision`, `blocked`, or `failed`).
    `asyncio.CancelledError` propagates directly before the write-started barrier.
    """
    from .zeta_client import Problem

    try:
        overview = await memory_client.overview()
    except Problem as exc:
        if exc.code in ("memory_format", "invalid_kind", "invalid"):
            return _ApplyOutcome(
                outcome="failed",
                result="failed",
                error_code=exc.code,
                detail="Memory project is not in the expected entry format.",
            )
        return _ApplyOutcome(
            outcome="blocked",
            result="failed",
            error_code=exc.code,
            detail="Memory engine unavailable before write; retry with a fresh exact approval command after recovery.",
        )

    overview_rev = overview.get("revision") if isinstance(overview, Mapping) else None
    kinds = overview.get("kinds") if isinstance(overview, Mapping) else None
    if (
        not isinstance(overview_rev, str)
        or not _MEMORY_REVISION_RE.fullmatch(overview_rev)
        or not isinstance(kinds, list)
    ):
        return _ApplyOutcome(
            outcome="blocked",
            result="failed",
            error_code="engine_unavailable",
            detail="Memory overview reply was malformed before write; retry with a fresh exact approval command.",
        )

    if overview_rev != claim.base_revision:
        return _ApplyOutcome(
            outcome="needs_revision",
            result="stale",
            error_code="conflict",
            detail="Memory changed since this proposal was drafted; review a new revision.",
            target_revision_after=overview_rev,
        )

    kind_map = {
        k["key"]: k
        for k in kinds
        if isinstance(k, Mapping) and isinstance(k.get("key"), str)
    }
    kind_bucket = kind_map.get(claim.memory_kind)
    if kind_bucket is None:
        return _ApplyOutcome(
            outcome="failed",
            result="failed",
            error_code="invalid_kind",
            detail="Target messaging memory kind is not present in the memory schema.",
        )

    if claim.operation == "update":
        entries = kind_bucket.get("entries")
        if not isinstance(entries, list) or not any(
            isinstance(e, Mapping) and e.get("id") == claim.memory_target
            for e in entries
        ):
            return _ApplyOutcome(
                outcome="needs_revision",
                result="stale",
                error_code="conflict",
                detail="Target memory entry no longer exists in this kind; review a new revision.",
                target_revision_after=overview_rev,
            )
        try:
            entry = await memory_client.entry(claim.memory_target)
        except Problem as exc:
            if exc.code == "not_found":
                return _ApplyOutcome(
                    outcome="needs_revision",
                    result="stale",
                    error_code="conflict",
                    detail="Target memory entry was removed before apply; review a new revision.",
                    target_revision_after=overview_rev,
                )
            return _ApplyOutcome(
                outcome="blocked",
                result="failed",
                error_code=exc.code,
                detail="Memory engine unavailable while verifying target entry before write; retry with a fresh exact approval command.",
            )
        if not isinstance(entry, Mapping):
            return _ApplyOutcome(
                outcome="blocked",
                result="failed",
                error_code="engine_unavailable",
                detail="Memory entry reply was malformed before write; retry with a fresh exact approval command.",
            )
        live_body = entry.get("body")
        live_kind = entry.get("kind")
        truncated = entry.get("truncated")
        if (
            live_kind != claim.memory_kind
            or truncated is not False
            or type(live_body) is not str
            or live_body.replace("\r\n", "\n").replace("\r", "\n")
            != claim.before_content
        ):
            return _ApplyOutcome(
                outcome="needs_revision",
                result="stale",
                error_code="conflict",
                detail="Target memory entry changed since proposal was drafted; review a new revision.",
                target_revision_after=overview_rev,
            )

    return None


def _map_memory_write_outcome(
    claim: ApprovalClaim,
    *,
    written: object = None,
    error: Exception | None = None,
) -> _ApplyOutcome:
    """Single typed mapper from zeta Serve `Memory.change` result/error to state outcome."""
    if error is not None:
        code = getattr(error, "code", None)
        if code in ("memory_stale", "memory_rejected"):
            return _ApplyOutcome(
                outcome="needs_revision",
                result="stale",
                error_code="conflict",
                detail="Zeta memory CAS conflict or target missing; review a new revision.",
            )
        if code in (
            "secret_refused",
            "content_blank",
            "content_too_long",
            "invalid_kind",
            "invalid",
            "memory_format",
        ):
            return _ApplyOutcome(
                outcome="failed",
                result="failed",
                error_code=code,
                detail="Zeta refused the memory change; nothing was saved.",
            )
        if code in ("memory_busy", "memory_unsupported", "memory_no_project"):
            return _ApplyOutcome(
                outcome="blocked",
                result="failed",
                error_code=code,
                detail="Memory engine refused write before apply; retry with a fresh exact approval command.",
            )
        reason = code if isinstance(code, str) and code.isascii() else "engine_error"
        return _ApplyOutcome(
            outcome="blocked",
            result="unknown",
            error_code="outcome_unknown",
            detail=_reconcile_detail(claim, reason=reason),
            reconcile_reason=reason,
        )

    new_rev = written.get("revision") if isinstance(written, Mapping) else None
    entry_id = written.get("entry_id") if isinstance(written, Mapping) else None
    valid_rev = isinstance(new_rev, str) and bool(
        _MEMORY_REVISION_RE.fullmatch(new_rev)
    )
    observed_rev = new_rev if valid_rev else None
    if not valid_rev:
        return _ApplyOutcome(
            outcome="blocked",
            result="unknown",
            error_code="outcome_unknown",
            detail=_reconcile_detail(claim, reason="invalid_revision"),
            reconcile_reason="invalid_revision",
        )
    if (
        claim.operation == "add" or claim.content != claim.before_content
    ) and new_rev == claim.base_revision:
        return _ApplyOutcome(
            outcome="blocked",
            result="unknown",
            error_code="outcome_unknown",
            detail=_reconcile_detail(
                claim, reason="unchanged_revision", after_rev=observed_rev
            ),
            memory_revision=observed_rev,
            target_revision_after=observed_rev,
            reconcile_reason="unchanged_revision",
        )
    if entry_id is None:
        return _ApplyOutcome(
            outcome="blocked",
            result="unknown",
            error_code="outcome_unknown",
            detail=_reconcile_detail(
                claim, reason="missing_entry_id", after_rev=observed_rev
            ),
            memory_revision=observed_rev,
            target_revision_after=observed_rev,
            reconcile_reason="missing_entry_id",
        )
    if not isinstance(entry_id, str) or not _MEMORY_ENTRY_ID_RE.fullmatch(entry_id):
        return _ApplyOutcome(
            outcome="blocked",
            result="unknown",
            error_code="outcome_unknown",
            detail=_reconcile_detail(
                claim, reason="invalid_entry_id", after_rev=observed_rev
            ),
            memory_revision=observed_rev,
            target_revision_after=observed_rev,
            reconcile_reason="invalid_entry_id",
        )
    if claim.operation == "update" and entry_id != claim.memory_target:
        return _ApplyOutcome(
            outcome="blocked",
            result="unknown",
            error_code="outcome_unknown",
            detail=_reconcile_detail(
                claim, reason="mismatched_entry_id", after_rev=observed_rev
            ),
            memory_revision=observed_rev,
            target_revision_after=observed_rev,
            reconcile_reason="mismatched_entry_id",
        )
    return _ApplyOutcome(
        outcome="applied",
        result="done",
        detail="Applied memory preference change via zeta serve.",
        memory_id=entry_id,
        memory_revision=new_rev,
        target_revision_after=new_rev,
    )


async def _commit_apply_outcome(
    claim: ApprovalClaim,
    mapped: _ApplyOutcome,
    *,
    emit_activity: Callable[[dict[str, object]], object] | None = None,
    at: datetime | None = None,
) -> dict[str, object]:
    try:
        receipt, activity = await asyncio.to_thread(
            finish_approval,
            claim,
            outcome=mapped.outcome,
            result=mapped.result,
            memory_id=mapped.memory_id,
            memory_revision=mapped.memory_revision,
            target_revision_after=mapped.target_revision_after,
            detail=mapped.detail,
            at=at,
        )
    except DatabaseBusy:
        detail = _reconcile_detail(
            claim,
            reason="database_busy_on_finish",
            after_rev=mapped.target_revision_after,
        )
        return {
            "error": "outcome_unknown",
            "read_after": "improvement.get",
            "detail": detail,
            "reconciliation": {
                "proposal_id": claim.proposal_id,
                "revision": claim.revision,
                "state": "approved",
                "result": "unknown",
                "operation": claim.operation,
                "target_name": claim.target_name,
                "target_revision_before": claim.base_revision,
                "target_revision_after": mapped.target_revision_after,
                "operator_event_id": claim.operator_event_id,
                "audit_id": claim.audit_id,
                "transition_id": claim.write_started_transition_id,
                "reason": "database_busy_on_finish",
            },
        }
    await _emit_activity_off_loop(emit_activity, activity)
    if mapped.outcome == "applied":
        return receipt
    reply: dict[str, object] = {
        "error": mapped.error_code or "invalid_state",
        "read_after": "improvement.get",
        "detail": mapped.detail,
    }
    if mapped.result == "unknown":
        reply["reconciliation"] = {
            "proposal_id": claim.proposal_id,
            "revision": claim.revision,
            "state": mapped.outcome,
            "result": mapped.result,
            "operation": claim.operation,
            "target_name": claim.target_name,
            "target_revision_before": claim.base_revision,
            "target_revision_after": mapped.target_revision_after,
            "operator_event_id": claim.operator_event_id,
            "audit_id": claim.audit_id,
            "transition_id": receipt["transition_id"],
            "reason": mapped.reconcile_reason or "unknown",
        }
    return reply


async def approve_proposal(
    active_event: ActiveEvent | Delivery | None,
    memory_client,
    library_client=None,
    *,
    audit_id: str | None = None,
    emit_activity: Callable[[dict[str, object]], object] | None = None,
    at: datetime | None = None,
    code_engine: bool = False,
) -> dict[str, object]:
    """Approve and apply one exact memory, skill, or role proposal via zeta Serve.

    All blocking SQLite and activity calls execute off the event loop via
    `asyncio.to_thread`. Memory goes through the `Memory` controller seam;
    skills and role briefs through the `ZetaLibrary` seam (home scope only).
    A code proposal goes to `code_flow.begin` (`code_engine`: the resident
    engine echoed every spawn feature).
    """
    from . import code_flow
    from .zeta_client import Problem

    if await asyncio.to_thread(_approval_target_kind, active_event) == "code":
        try:
            return await asyncio.to_thread(
                code_flow.begin,
                active_event,
                engine_ready=code_engine,
                audit_id=audit_id,
                at=at,
            )
        except ImprovementError as exc:
            reply = {"error": exc.code, "detail": str(exc)}
            if exc.code in ("stale_revision", "invalid_state"):
                reply["read_after"] = "improvement.get"
            return reply
        except DatabaseBusy as exc:
            return {
                "error": "database_busy",
                "read_after": "improvement.get",
                "detail": str(exc),
            }

    # Phase 1: Atomic SQLite claim (`pending` / retryable `blocked` / pre-write `approved` -> `approved`).
    try:
        phase1 = await asyncio.to_thread(
            begin_approval, active_event, audit_id=audit_id, at=at
        )
    except ImprovementError as exc:
        reply: dict[str, object] = {"error": exc.code, "detail": str(exc)}
        if exc.code in ("conflict", "outcome_unknown", "stale_revision"):
            reply["read_after"] = "improvement.get"
        return reply
    except DatabaseBusy as exc:
        return {
            "error": "database_busy",
            "read_after": "improvement.get",
            "detail": str(exc),
        }

    if isinstance(phase1, _ApprovalRefusal):
        return {"error": phase1.code, "detail": phase1.detail}
    if phase1.replay_receipt is not None:
        return phase1.replay_receipt
    if phase1.reconcile is not None:
        return await _library_exclusive(
            phase1.reconcile.proposal_db_id,
            lambda: _settle_library_apply(
                phase1.reconcile, library_client, emit_activity=emit_activity, at=at
            ),
        )
    claim = phase1.claim
    assert claim is not None
    if isinstance(claim.plan, _LibraryTargetPlan):
        return await _library_exclusive(
            claim.proposal_db_id,
            lambda: _apply_library(
                claim, library_client, emit_activity=emit_activity, at=at
            ),
        )

    # Phase 2A: Live read-only target/base verification while `approved` (before write start).
    pre_outcome = await _verify_live_memory_target(claim, memory_client)
    if pre_outcome is not None:
        return await _commit_apply_outcome(
            claim, pre_outcome, emit_activity=emit_activity, at=at
        )

    # Phase 2B: Atomic SQLite write-started barrier right before external write RPC.
    started = await _write_started(claim, at=at)
    if isinstance(started, dict):
        return started
    claim = started

    # Phase 2C: Execute zeta Serve CAS write using exact `claim.base_revision`.
    try:
        written = await memory_client.change(
            claim.operation,
            claim.base_revision,
            claim.memory_target,
            kind=(claim.memory_kind if claim.operation == "add" else None),
            content=claim.content,
        )
    except Problem as exc:
        mapped = _map_memory_write_outcome(claim, error=exc)
    else:
        mapped = _map_memory_write_outcome(claim, written=written)

    # Phase 3: Atomically commit `approved -> outcome`, update evidence, emit activity.
    return await _commit_apply_outcome(
        claim, mapped, emit_activity=emit_activity, at=at
    )


async def _write_started(
    claim: ApprovalClaim, *, at: datetime | None
) -> ApprovalClaim | dict[str, object]:
    try:
        return await asyncio.to_thread(mark_write_started, claim, at=at)
    except ImprovementError as exc:
        return {
            "error": exc.code,
            "read_after": "improvement.get",
            "detail": str(exc),
        }
    except DatabaseBusy:
        return {
            "error": "database_busy",
            "read_after": "improvement.get",
            "detail": "Database busy before the write; inspect improvement.get.",
        }


# ---- NM-265 S5: skills and role briefs through the zeta library seam ----

# Proposal ids with a library apply, reconcile, or rollback running in this
# process. One event loop owns it, so the check and add need no lock. It keeps
# a reconcile read from settling a write that is still in flight.
_LIBRARY_IN_FLIGHT: set[int] = set()


async def _library_exclusive(proposal_db_id: int, run) -> dict[str, object]:
    if proposal_db_id in _LIBRARY_IN_FLIGHT:
        return {
            "error": "outcome_unknown",
            "read_after": "improvement.get",
            "detail": "a change to this item is already running; read improvement.get after it ends.",
        }
    _LIBRARY_IN_FLIGHT.add(proposal_db_id)
    try:
        return await run()
    finally:
        _LIBRARY_IN_FLIGHT.discard(proposal_db_id)


def _unsettled(detail: str) -> _ApplyOutcome:
    return _ApplyOutcome(
        outcome="blocked",
        result="failed",
        error_code="library_unavailable",
        detail=detail,
    )


def _library_pre_write_outcome(exc) -> _ApplyOutcome:
    """A read refusal before the write: nothing was written."""
    if exc.code == "packaged_read_only":
        return _ApplyOutcome(
            outcome="failed",
            result="failed",
            error_code="packaged_read_only",
            detail="A packaged skill or role brief is read-only; nothing was written.",
        )
    if exc.code in _PROMPT_REFUSALS:
        return replace(_unsettled(_PROMPT_REFUSALS[exc.code]), error_code=exc.code)
    code = exc.code if exc.code in ("library_unsupported", "library_busy") else None
    return replace(
        _unsettled(
            "The library could not be read before the write; retry with a fresh exact approval command."
        ),
        error_code=code or "library_unavailable",
    )


# Prompt refusals before any write: the live file is not one this workflow can
# write over (fixed text only; no document or zeta detail).
_PROMPT_REFUSALS = {
    "protected_rules": "Prompt change would touch protected rules; nothing was written.",
    "prompt_unreadable": "The prompt file is redacted, unsafe, or has no learned part; nothing was written. Run bin/nm up agent, then send a fresh exact approval command.",
}


def _round_trip(item) -> bool:
    """A home file zeta returns whole and unmasked, so its bytes are known."""
    return (
        item.source == "home"
        and item.editable is True
        and item.redacted is False
        and item.truncated is False
        and isinstance(item.document, str)
    )


async def _verify_live_library_target(
    claim: ApprovalClaim, library
) -> _ApplyOutcome | None:
    """Pre-write check while `approved`: the home target is still exactly the
    reviewed before state. `None` means go ahead."""
    from .zeta_client import Problem

    plan = claim.plan
    try:
        item = await library.read(plan.kind, plan.name)
        effective = (
            await library.read(plan.kind, plan.name, scope="effective")
            if plan.operation == "create" and item is None
            else None
        )
    except Problem as exc:
        return _library_pre_write_outcome(exc)
    stale = _ApplyOutcome(
        outcome="needs_revision",
        result="stale",
        error_code="conflict",
        detail="The target changed since this proposal was drafted; review a new revision.",
        target_revision_after=item.revision if item is not None else None,
    )
    if plan.operation == "create":
        if item is not None:
            return stale
        if effective is not None and effective.source == "packaged":
            return _library_pre_write_outcome(
                Problem(422, "packaged_read_only", "packaged")
            )
        if effective is not None:
            return stale
        return None
    if item is None or item.revision != plan.base_revision:
        return stale
    if not _round_trip(item):
        return _ApplyOutcome(
            outcome="failed",
            result="failed",
            error_code="not_round_trip",
            detail="zeta gives no exact editable copy of this skill or role brief; nothing was written.",
        )
    if item.document != plan.before_document:
        return stale
    return None


async def _library_state(claim_plan: _LibraryTargetPlan, library, *, after: bool):
    """Read the home target and name which side of one write it is on:
    `after` (exact written bytes), `before` (exact prior bytes, or absent for a
    create), or `other`. `after=False` reads it for a rollback, where the sides swap."""
    from .zeta_client import Problem

    try:
        item = await library.read(claim_plan.kind, claim_plan.name)
    except Problem:
        return "other", None
    return _library_side(claim_plan, item, after=after)


def _library_side(plan: _LibraryTargetPlan, item, *, after: bool):
    """Which side of one write a successful home read `item` is on."""
    installed = (
        item is not None
        and _round_trip(item)
        and item.revision == plan.after_revision
        and item.document == plan.after_document
    )
    if plan.operation == "create":
        prior = item is None
    else:
        prior = (
            item is not None
            and _round_trip(item)
            and item.revision == plan.base_revision
            and item.document == plan.before_document
        )
    revision = item.revision if item is not None else None
    if installed:
        return ("after" if after else "before"), revision
    if prior:
        return ("before" if after else "after"), revision
    return "other", revision


async def _reconciled_apply(
    claim: ApprovalClaim, library, reason: str
) -> _ApplyOutcome:
    """Settle an apply whose write outcome is unknown by one read; never a write."""
    side, revision = await _library_state(claim.plan, library, after=True)
    if side == "after":
        return _ApplyOutcome(
            outcome="applied",
            result="done",
            detail="Applied library change confirmed by reading the installed document.",
            target_revision_after=claim.plan.after_revision,
        )
    if side == "before":
        return _ApplyOutcome(
            outcome="blocked",
            result="failed",
            error_code="not_applied",
            detail="The write did not change the library item; send a fresh exact approval command to retry.",
        )
    return _ApplyOutcome(
        outcome="blocked",
        result="unknown",
        error_code="outcome_unknown",
        detail=_reconcile_detail(claim, reason=reason, after_rev=revision),
        target_revision_after=None,
        reconcile_reason=reason,
    )


def _map_library_write_outcome(
    claim: ApprovalClaim, *, error=None, revision: object = None
) -> _ApplyOutcome | None:
    """A typed write outcome, or None when only a read can tell what happened."""
    if error is not None:
        code = getattr(error, "code", None)
        if code in ("secret_detected", "invalid_document", "packaged_read_only"):
            return _ApplyOutcome(
                outcome="failed",
                result="failed",
                error_code=code,
                detail="zeta refused the document before writing; nothing was saved.",
            )
        if code in ("library_stale", "not_found"):
            return _ApplyOutcome(
                outcome="needs_revision",
                result="stale",
                error_code="conflict",
                detail="The target changed before the write; review a new revision.",
            )
        if code in (
            "library_busy",
            "library_unsupported",
            "invalid",
            *_PROMPT_REFUSALS,
        ):
            return replace(
                _unsettled(
                    "zeta refused the write before any change; retry with a fresh exact approval command."
                ),
                error_code=code,
            )
        return None
    if revision == claim.plan.after_revision:
        return _ApplyOutcome(
            outcome="applied",
            result="done",
            detail="Applied library change via zeta serve.",
            target_revision_after=claim.plan.after_revision,
        )
    return None


async def _apply_library(
    claim: ApprovalClaim,
    library,
    *,
    emit_activity: Callable[[dict[str, object]], object] | None,
    at: datetime | None,
) -> dict[str, object]:
    from .zeta_client import Problem

    plan = claim.plan
    pre_outcome = await _verify_live_library_target(claim, library)
    if pre_outcome is not None:
        return await _commit_apply_outcome(
            claim, pre_outcome, emit_activity=emit_activity, at=at
        )
    started = await _write_started(claim, at=at)
    if isinstance(started, dict):
        return started
    claim = started
    try:
        revision = await library.write(
            plan.kind, plan.name, plan.after_document, revision=plan.base_revision
        )
    except Problem as exc:
        mapped = _map_library_write_outcome(claim, error=exc)
    else:
        mapped = _map_library_write_outcome(claim, revision=revision)
    if mapped is None:
        mapped = await _reconciled_apply(claim, library, "write_outcome_unknown")
    return await _commit_apply_outcome(
        claim, mapped, emit_activity=emit_activity, at=at
    )


async def _settle_library_apply(
    claim: ApprovalClaim,
    library,
    *,
    emit_activity: Callable[[dict[str, object]], object] | None,
    at: datetime | None,
) -> dict[str, object]:
    """A fresh exact approval met an apply with an unknown outcome: read and
    settle it. A still-unknown target adds no transition and writes nothing."""
    mapped = await _reconciled_apply(claim, library, "earlier_write_unknown")
    if mapped.result == "unknown":
        return {
            "error": "outcome_unknown",
            "read_after": "improvement.get",
            "detail": mapped.detail,
        }
    return await _commit_apply_outcome(
        claim, mapped, emit_activity=emit_activity, at=at
    )


# ---- rollback of an applied skill or role brief ----

_ROLLBACK_CMD_RE = re.compile(r"^rollback (imp-[0-9]{1,18})$", re.ASCII)


def parse_rollback_command(raw_text: object) -> tuple[str, int, str]:
    """Parse one exact standalone `rollback IMP-<id>` operator command, with
    the same trimming and case rules as `parse_approval_command`."""
    refused = ImprovementError(
        "rollback_text_mismatch",
        "active message is not an exact standalone rollback command",
    )
    if type(raw_text) is not str:
        raise refused
    lowered = raw_text.strip(_ASCII_EDGE_WS).lower()
    if not lowered.isascii():
        raise refused
    match = _ROLLBACK_CMD_RE.fullmatch(lowered)
    if match is None:
        raise refused
    return match.group(1).upper(), 0, lowered


@dataclass(frozen=True, slots=True)
class RollbackClaim:
    """One authorized rollback of the current applied library revision."""

    proposal_db_id: int
    proposal_id: str
    revision: int
    target_kind: str
    target_name: str
    plan: _LibraryTargetPlan
    applied_transition_id: int
    operator_event_id: str | None
    audit_id: str | None
    latest_transition_id: int
    # True: the latest transition is a rollback whose outcome is unknown.
    reconcile: bool = False

    @property
    def operation(self) -> str:
        return "delete" if self.plan.operation == "create" else "restore"


def _is_rollback_unknown(latest) -> bool:
    return (
        latest is not None
        and latest["rollback_of_id"] is not None
        and latest["from_state"] == "applied"
        and latest["to_state"] == "applied"
        and latest["result"] == "unknown"
    )


def _rollback_receipt(claim: RollbackClaim, row, *, already: bool) -> dict:
    """Metadata-only rollback receipt; never documents or diffs."""
    return {
        "proposal_id": claim.proposal_id,
        "revision": claim.revision,
        "state": row["to_state"],
        "target_kind": claim.target_kind,
        "target_name": claim.target_name,
        "operation": claim.operation,
        "target_revision_before": row["target_revision_before"],
        "target_revision_after": row["target_revision_after"],
        "operator_event_id": row["operator_event_id"],
        "audit_id": row["audit_id"],
        "transition_id": row["id"],
        "rollback_of_id": row["rollback_of_id"],
        "already_rolled_back": already,
    }


def _rollback_authority(db, active_event, web_revision):
    """(public id, revision or None, operator event id or None)."""
    if web_revision is not None:
        return None, web_revision, None
    event_id, _channel, public_id, _rev, _cmd = _verify_operator_approval_event(
        db, active_event, parse=parse_rollback_command
    )
    return public_id, None, event_id


def begin_rollback(
    active_event: ActiveEvent | Delivery | None = None,
    *,
    proposal_id: str | None = None,
    revision: int | None = None,
    audit_id: str | None = None,
) -> RollbackClaim | dict[str, object]:
    """Phase 1 (read-only SQLite): verify authority and the applied receipt.

    Agent path: the active web/iMessage event is exactly `rollback IMP-<id>`.
    Web path: the operator's confirmed request names `proposal_id` and the
    `revision` it showed. A rolled-back revision returns its first receipt.
    """
    clean_audit_id = _validate_audit_id(audit_id)
    web = proposal_id is not None
    if web and (
        type(proposal_id) is not str
        or not _PROPOSAL_ID_RE.fullmatch(proposal_id)
        or type(revision) is not int
        or revision < 1
    ):
        raise ImprovementError("invalid_params", "invalid proposal id or revision")
    with closing(connect("agent")) as db, transaction(db):
        _ensure_schema(db)
        public_id, web_revision, event_id = _rollback_authority(
            db, active_event, revision if web else None
        )
        public_id = proposal_id if web else public_id
        prop = db.execute(
            "SELECT * FROM improvement_proposals WHERE public_id=?", (public_id,)
        ).fetchone()
        if prop is None:
            raise ImprovementError("not_found", "improvement proposal not found")
        current = prop["current_revision"]
        if web_revision is not None and web_revision != current:
            raise ImprovementError(
                "stale_revision", "proposal revision is stale; read it again"
            )
        rev = db.execute(
            """SELECT * FROM improvement_proposal_revisions
               WHERE proposal_id=? AND revision=?""",
            (prop["id"], current),
        ).fetchone()
        if rev is None:
            raise ImprovementError("not_found", "proposal revision not found")
        if rev["target_kind"] not in LIBRARY_KINDS:
            raise ImprovementError(
                "unsupported_target_kind",
                "only skill and role proposals roll back here; memory has its own undo",
            )
        if prop["state"] not in ("applied", "rolled_back"):
            raise ImprovementError("invalid_state", "proposal is not applied")
        plan = _validate_plan(rev)
        expected_hash = compute_content_hash(
            target_kind=rev["target_kind"],
            target_name=rev["target_name"],
            base_revision=rev["base_revision"],
            before_document=rev["before_document"],
            after_document=rev["after_document"],
            diff=rev["diff"],
        )
        if not secrets.compare_digest(str(rev["content_hash"]), expected_hash):
            raise ImprovementError(
                "content_hash_mismatch",
                "proposal content hash does not match stored revision documents",
            )
        applied = db.execute(
            """SELECT * FROM improvement_transitions
               WHERE proposal_id=? AND proposal_revision=?
                 AND to_state='applied' AND result='done' AND from_state != 'applied'
               ORDER BY id ASC""",
            (prop["id"], current),
        ).fetchall()
        if len(applied) != 1 or applied[0]["target_revision_after"] != (
            plan.after_revision
        ):
            raise ImprovementError(
                "invalid_state", "applied proposal has no exact apply receipt"
            )
        latest = _latest_transition(db, prop["id"], current)
        claim = RollbackClaim(
            proposal_db_id=prop["id"],
            proposal_id=public_id,
            revision=current,
            target_kind=rev["target_kind"],
            target_name=rev["target_name"],
            plan=plan,
            applied_transition_id=applied[0]["id"],
            operator_event_id=event_id,
            audit_id=clean_audit_id,
            latest_transition_id=latest["id"],
        )
        if prop["state"] == "rolled_back":
            done = db.execute(
                """SELECT * FROM improvement_transitions
                   WHERE proposal_id=? AND proposal_revision=?
                     AND to_state='rolled_back' AND result='done'
                   ORDER BY id ASC LIMIT 1""",
                (prop["id"], current),
            ).fetchone()
            if done is None:
                raise ImprovementError(
                    "invalid_state", "rolled back proposal has no rollback receipt"
                )
            return _rollback_receipt(claim, done, already=True)
        if _is_rollback_unknown(latest):
            prior = latest["operator_event_id"]
            if prior is not None and (prior == event_id or _event_is_active(db, prior)):
                raise ImprovementError(
                    "outcome_unknown",
                    "a rollback is already running or its outcome is unknown; inspect improvement.get",
                )
            return replace(claim, reconcile=True)
        return claim


def mark_rollback_started(
    claim: RollbackClaim, active_event=None, *, at: datetime | None = None
) -> int:
    """Phase 2 (atomic SQLite): re-verify and commit the rollback barrier
    (`applied -> applied`, result `unknown`) right before the zeta write."""
    now = _utc_now(at)
    with closing(connect("agent")) as db, transaction(db, write=True):
        _ensure_schema(db)
        if claim.operator_event_id is not None:
            event_id = _rollback_authority(db, active_event, None)[2]
            if event_id != claim.operator_event_id:
                raise ImprovementError("conflict", "active event changed")
        prop = db.execute(
            "SELECT state, current_revision FROM improvement_proposals WHERE id=?",
            (claim.proposal_db_id,),
        ).fetchone()
        latest = _latest_transition(db, claim.proposal_db_id, claim.revision)
        if (
            prop is None
            or prop["state"] != "applied"
            or prop["current_revision"] != claim.revision
            or latest is None
            or latest["id"] != claim.latest_transition_id
        ):
            raise ImprovementError(
                "conflict", "proposal changed before the rollback write"
            )
        cur = db.execute(
            """INSERT INTO improvement_transitions (
                proposal_id, proposal_revision, actor, operator_event_id,
                from_state, to_state, target_revision_before, audit_id,
                result, detail, rollback_of_id, created_at
            ) VALUES (?, ?, 'operator', ?, 'applied', 'applied', ?, ?, 'unknown', ?, ?, ?)""",
            (
                claim.proposal_db_id,
                claim.revision,
                claim.operator_event_id,
                claim.plan.after_revision,
                claim.audit_id,
                f"Dispatched {claim.target_kind} rollback to zeta serve; outcome pending.",
                claim.applied_transition_id,
                now,
            ),
        )
        db.execute(
            "UPDATE improvement_proposals SET updated_at=? WHERE id=?",
            (now, claim.proposal_db_id),
        )
        return cur.lastrowid


def finish_rollback(
    claim: RollbackClaim,
    *,
    expected_latest_id: int,
    outcome: Literal["rolled_back", "applied"],
    result: Literal["done", "stale", "failed", "unknown"],
    target_revision_after: str | None = None,
    detail: str = "",
    at: datetime | None = None,
) -> tuple[dict[str, object], dict[str, object] | None]:
    """Phase 3 (atomic SQLite): settle a rollback barrier.

    `rolled_back` needs `done` and the exact restored revision (the base
    revision for a restore, none for a delete). `applied` records a rollback
    that changed nothing (`stale`/`failed`) or is still `unknown`."""
    restored = claim.plan.base_revision if claim.plan.operation == "update" else None
    if outcome == "rolled_back":
        if result != "done" or target_revision_after != restored:
            raise ImprovementError(
                "invalid_params",
                "rolled back outcome requires the exact restored revision",
            )
    elif outcome != "applied" or result == "done":
        raise ImprovementError("invalid_params", "unsupported rollback outcome")
    safe_detail = _normalize_optional_text(detail, "detail", 300)
    now = _utc_now(at)
    with closing(connect("agent")) as db, transaction(db, write=True):
        _ensure_schema(db)
        prop = db.execute(
            "SELECT state, current_revision FROM improvement_proposals WHERE id=?",
            (claim.proposal_db_id,),
        ).fetchone()
        latest = _latest_transition(db, claim.proposal_db_id, claim.revision)
        if (
            prop is None
            or prop["state"] != "applied"
            or prop["current_revision"] != claim.revision
            or latest is None
            or latest["id"] != expected_latest_id
            or not _is_rollback_unknown(latest)
        ):
            raise ImprovementError(
                "invalid_state", "rollback is no longer the active in-flight change"
            )
        cur = db.execute(
            """INSERT INTO improvement_transitions (
                proposal_id, proposal_revision, actor, operator_event_id,
                from_state, to_state, target_revision_before, target_revision_after,
                audit_id, result, detail, rollback_of_id, created_at
            ) VALUES (?, ?, 'system', ?, 'applied', ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                claim.proposal_db_id,
                claim.revision,
                claim.operator_event_id,
                outcome,
                claim.plan.after_revision,
                target_revision_after,
                claim.audit_id,
                result,
                safe_detail,
                claim.applied_transition_id,
                now,
            ),
        )
        if outcome == "rolled_back":
            _set_proposal_outcome(
                db, claim.proposal_db_id, claim.revision, "applied", "rolled_back", now
            )
        row = db.execute(
            "SELECT * FROM improvement_transitions WHERE id=?", (cur.lastrowid,)
        ).fetchone()
        receipt = _rollback_receipt(claim, row, already=False)
        activity = (
            proposal_activity_event(
                proposal_id=claim.proposal_id,
                revision=claim.revision,
                transition_id=cur.lastrowid,
                target_kind=claim.target_kind,
                target_name=claim.target_name,
                state="rolled_back",
                result="done",
                occurred_at=now,
                operator_event_id=claim.operator_event_id,
                audit_id=claim.audit_id,
                target_revision=target_revision_after,
                activation="pending" if claim.target_kind == PROMPT_KIND else None,
            )
            if outcome == "rolled_back"
            else None
        )
        return receipt, activity


async def _rollback_write(claim: RollbackClaim, library):
    """Dispatch exactly one rollback write; (outcome, result, revision, code)
    or None when only a read can tell what happened."""
    from .zeta_client import Problem

    plan = claim.plan
    restored = plan.base_revision if plan.operation == "update" else None
    try:
        if plan.operation == "create":
            await library.delete(plan.kind, plan.name, revision=plan.after_revision)
            revision = None
        else:
            revision = await library.write(
                plan.kind, plan.name, plan.before_document, revision=plan.after_revision
            )
    except Problem as exc:
        if exc.code in ("library_stale", "not_found"):
            return "applied", "stale", None, "conflict"
        if exc.code in (
            "secret_detected",
            "invalid_document",
            "packaged_read_only",
            "library_busy",
            "library_unsupported",
            "invalid",
            *_PROMPT_REFUSALS,
        ):
            return "applied", "failed", None, exc.code
        return None
    if revision != restored:
        return None
    return "rolled_back", "done", restored, None


async def rollback_proposal(
    library,
    active_event: ActiveEvent | Delivery | None = None,
    *,
    proposal_id: str | None = None,
    revision: int | None = None,
    audit_id: str | None = None,
    emit_activity: Callable[[dict[str, object]], object] | None = None,
    at: datetime | None = None,
) -> dict[str, object]:
    """Roll back the current applied skill/role revision to its exact before
    state: restore the saved before document, or delete a created file, only
    while the installed revision is the one this proposal applied."""
    try:
        claim = await asyncio.to_thread(
            begin_rollback,
            active_event,
            proposal_id=proposal_id,
            revision=revision,
            audit_id=audit_id,
        )
    except ImprovementError as exc:
        return {"error": exc.code, "detail": str(exc), "read_after": "improvement.get"}
    except DatabaseBusy as exc:
        return {
            "error": "database_busy",
            "read_after": "improvement.get",
            "detail": str(exc),
        }
    if isinstance(claim, dict):
        return claim
    return await _library_exclusive(
        claim.proposal_db_id,
        lambda: _run_rollback(claim, library, active_event, emit_activity, at),
    )


async def _run_rollback(claim, library, active_event, emit_activity, at):
    def reply(code, detail, **extra):
        return {
            "error": code,
            "read_after": "improvement.get",
            "detail": detail,
            **extra,
        }

    if claim.reconcile:
        expected = claim.latest_transition_id
        side, _rev = await _library_state(claim.plan, library, after=False)
        if side == "other":
            return reply(
                "outcome_unknown",
                "the rollback outcome is still unknown; inspect the target.",
            )
    else:
        from .zeta_client import Problem

        try:
            item = await library.read(claim.plan.kind, claim.plan.name)
        except Problem as exc:
            # Unreadable is not changed: nothing is known about the file yet.
            return reply(
                _library_pre_write_outcome(exc).error_code,
                "the skill or role brief could not be read before the rollback; nothing was changed. retry the rollback.",
            )
        side, _rev = _library_side(claim.plan, item, after=False)
        if side != "before":
            # Not the exact applied bytes (changed or removed).
            return reply(
                "conflict",
                "the installed target is not the applied revision; nothing was changed.",
            )
        try:
            expected = await asyncio.to_thread(
                mark_rollback_started, claim, active_event, at=at
            )
        except ImprovementError as exc:
            return reply(exc.code, str(exc))
        except DatabaseBusy:
            return reply("database_busy", "database busy before the rollback write.")
        written = await _rollback_write(claim, library)
        if written is not None:
            outcome, result, revision, code = written
            return await _settle_rollback(
                claim, expected, outcome, result, revision, code, emit_activity, at
            )
        side, _rev = await _library_state(claim.plan, library, after=False)
    restored = claim.plan.base_revision if claim.plan.operation == "update" else None
    if side == "after":
        return await _settle_rollback(
            claim, expected, "rolled_back", "done", restored, None, emit_activity, at
        )
    if side == "before":
        return await _settle_rollback(
            claim,
            expected,
            "applied",
            "failed",
            None,
            "not_rolled_back",
            emit_activity,
            at,
        )
    if claim.reconcile:
        return reply("outcome_unknown", "the rollback outcome is still unknown.")
    return await _settle_rollback(
        claim,
        expected,
        "applied",
        "unknown",
        None,
        "outcome_unknown",
        emit_activity,
        at,
    )


async def _settle_rollback(
    claim, expected, outcome, result, revision, code, emit_activity, at
):
    details = {
        "done": "Rolled back to the exact saved before state via zeta serve.",
        "stale": "The installed item changed before the rollback write; nothing was changed.",
        "failed": "zeta refused the rollback or it made no change; nothing was changed.",
        "unknown": "Rollback outcome unknown; inspect the target before retrying.",
    }
    try:
        receipt, activity = await asyncio.to_thread(
            finish_rollback,
            claim,
            expected_latest_id=expected,
            outcome=outcome,
            result=result,
            target_revision_after=revision,
            detail=details[result],
            at=at,
        )
    except ImprovementError as exc:
        return {"error": exc.code, "read_after": "improvement.get", "detail": str(exc)}
    except DatabaseBusy:
        return {
            "error": "outcome_unknown",
            "read_after": "improvement.get",
            "detail": "database busy after the rollback write; inspect improvement.get.",
        }
    await _emit_activity_off_loop(emit_activity, activity)
    if outcome == "rolled_back":
        return receipt
    return {
        "error": code or "invalid_state",
        "read_after": "improvement.get",
        "detail": details[result],
        "transition_id": receipt["transition_id"],
    }


# ---- NM-265 S6: activation of an applied or rolled-back prompt change ----
#
# A prompt write changes only the file; the resident session keeps its prompt
# until zeta refreshes it while idle. The runner calls `activate_prompt` at
# each idle pass before it dispatches the next event: the latest prompt change
# with no activation receipt after it is refreshed on the owner connection and
# then gets one append-only system receipt (`applied -> applied` or
# `rolled_back -> rolled_back`). Busy, detached, or changing states leave it
# pending for the next idle pass; nothing times out.


@dataclass(frozen=True, slots=True)
class PendingActivation:
    proposal_db_id: int
    proposal_id: str
    revision: int
    state: str
    # The learned revision the change installed (None: the learned part is empty).
    learned_revision: str | None
    change_id: int


_PROMPT_CHANGES = """
    SELECT t.id, t.proposal_id, t.proposal_revision, t.to_state,
           t.target_revision_after, t.activation_scope, t.from_state, t.result
    FROM improvement_transitions t
    JOIN improvement_proposal_revisions r
      ON r.proposal_id = t.proposal_id AND r.revision = t.proposal_revision
    WHERE r.target_kind = 'prompt' AND t.result IN ('done', 'failed') AND (
        (t.result = 'done' AND t.to_state = 'applied' AND t.from_state != 'applied')
        OR (t.result = 'done' AND t.to_state = 'rolled_back' AND t.from_state = 'applied')
        OR (t.from_state = t.to_state AND t.activation_scope IN (?, ?))
    )
"""


def _is_activation(row) -> bool:
    return row["from_state"] == row["to_state"] and row["activation_scope"] in (
        ACTIVE_SCOPE,
        RESTART_SCOPE,
    )


def _pending_activation(db) -> PendingActivation | None:
    if not _table_exists(db, "improvement_transitions"):
        return None
    latest = db.execute(
        _PROMPT_CHANGES + " ORDER BY t.id DESC LIMIT 1", (ACTIVE_SCOPE, RESTART_SCOPE)
    ).fetchone()
    if latest is None or _is_activation(latest):
        return None
    public_id = db.execute(
        "SELECT public_id FROM improvement_proposals WHERE id=?",
        (latest["proposal_id"],),
    ).fetchone()["public_id"]
    return PendingActivation(
        proposal_db_id=latest["proposal_id"],
        proposal_id=public_id,
        revision=latest["proposal_revision"],
        state=latest["to_state"],
        learned_revision=latest["target_revision_after"],
        change_id=latest["id"],
    )


def pending_activation() -> PendingActivation | None:
    """The latest prompt change still waiting for the resident to load it."""
    with closing(connect("agent")) as db:
        return _pending_activation(db)


def record_activation(
    pending: PendingActivation, *, active: bool, at: datetime | None = None
) -> dict[str, object] | None:
    """Append the one activation receipt; None (and nothing written) when
    another change or an in-flight write came after `pending`."""
    now = _utc_now(at)
    with closing(connect("agent")) as db, transaction(db, write=True):
        _ensure_schema(db)
        if _pending_activation(db) != pending:
            return None
        prop = db.execute(
            "SELECT state, current_revision FROM improvement_proposals WHERE id=?",
            (pending.proposal_db_id,),
        ).fetchone()
        in_flight = db.execute(
            """SELECT 1 FROM improvement_transitions
               WHERE proposal_id=? AND id > ? AND result='unknown' LIMIT 1""",
            (pending.proposal_db_id, pending.change_id),
        ).fetchone()
        if (
            prop is None
            or prop["state"] != pending.state
            or prop["current_revision"] != pending.revision
            or in_flight is not None
        ):
            return None
        detail = (
            "The idle resident session loaded the prompt change."
            if active
            else "Restart the agent to load prompt changes."
        )
        cur = db.execute(
            """INSERT INTO improvement_transitions (
                proposal_id, proposal_revision, actor, from_state, to_state,
                target_revision_after, activation_scope, result, detail, created_at
            ) VALUES (?, ?, 'system', ?, ?, ?, ?, ?, ?, ?)""",
            (
                pending.proposal_db_id,
                pending.revision,
                pending.state,
                pending.state,
                pending.learned_revision,
                ACTIVE_SCOPE if active else RESTART_SCOPE,
                "done" if active else "failed",
                detail,
                now,
            ),
        )
        db.execute(
            "UPDATE improvement_proposals SET updated_at=? WHERE id=?",
            (now, pending.proposal_db_id),
        )
        return proposal_activity_event(
            proposal_id=pending.proposal_id,
            revision=pending.revision,
            transition_id=cur.lastrowid,
            target_kind=PROMPT_KIND,
            target_name=PROMPT_TARGET,
            state=pending.state,
            result="done" if active else "failed",
            occurred_at=now,
            target_revision=pending.learned_revision,
            activation="active" if active else "failed",
        )


def _activation_facts(db, proposal_db_id: int, state: str) -> str | None:
    """`pending`, `active`, or `failed` for a prompt proposal's latest change:
    any later activation receipt (of any prompt proposal) counts, because a
    refresh loads the whole file."""
    if state not in ("applied", "rolled_back"):
        return None
    change = db.execute(
        _PROMPT_CHANGES + " AND t.proposal_id = ? ORDER BY t.id DESC LIMIT 1",
        (ACTIVE_SCOPE, RESTART_SCOPE, proposal_db_id),
    ).fetchone()
    while change is not None and _is_activation(change):
        change = db.execute(
            _PROMPT_CHANGES
            + " AND t.proposal_id = ? AND t.id < ? ORDER BY t.id DESC LIMIT 1",
            (ACTIVE_SCOPE, RESTART_SCOPE, proposal_db_id, change["id"]),
        ).fetchone()
    if change is None:
        return None
    receipt = db.execute(
        _PROMPT_CHANGES + " AND t.id > ? ORDER BY t.id DESC",
        (ACTIVE_SCOPE, RESTART_SCOPE, change["id"]),
    ).fetchall()
    receipts = [r for r in receipt if _is_activation(r)]
    if any(r["activation_scope"] == ACTIVE_SCOPE for r in receipts):
        return "active"
    return "failed" if receipts else "pending"


async def activate_prompt(
    client,
    session_id: str,
    *,
    emit_activity: Callable[[dict[str, object]], object] | None = None,
) -> str | None:
    """Load the latest prompt change into the idle resident session on its
    owner `client`. Returns `active`, `failed`, or None (still pending).

    Only proof counts: `active` needs zeta's `active_revision` to equal the
    file revision whose learned part is the one the change wrote. A resident
    that already runs it (after a restart, resume rebuilds the prompt from the
    file) settles without a refresh."""
    from .zeta_client import Problem, Rejected
    from .zeta_instructions import owner_read, refresh

    pending = await asyncio.to_thread(pending_activation)
    if pending is None:
        return None
    try:
        current = await owner_read(client)
        expected = pending.learned_revision or revision_of_empty()
        if current.learned_revision != expected:
            # Another write is on its way, or the file changed elsewhere.
            _LOG.info("prompt activation waits: learned part is not the change")
            return None
        active = current.active_revision == current.file_revision
        if not active:
            active = await refresh(client, session_id) == current.file_revision
            if not active:
                return None
    except Rejected as exc:
        if exc.safe_code == "home_instruction_not_applicable":
            active = False  # home_instruction_not_applicable: a custom prompt recipe
        else:
            # refresh busy (a turn or wake), no owned session, or the lock:
            # the next idle pass tries again.
            _LOG.info("prompt activation pending code=%s", exc.safe_code or exc.code)
            return None
    except Problem as exc:
        _LOG.info("prompt activation pending code=%s", exc.code)
        return None
    except KeyError, TypeError, ValueError:
        _LOG.info("prompt activation pending: invalid engine reply")
        return None
    activity = await asyncio.to_thread(record_activation, pending, active=active)
    if activity is None:
        return None
    await _emit_activity_off_loop(emit_activity, activity)
    return "active" if active else "failed"


def revision_of_empty() -> str:
    from .zeta_library import revision_of

    return revision_of("")
