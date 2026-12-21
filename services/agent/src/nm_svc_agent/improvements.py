"""Private correction ledger and retention for hosted-agent self-improvement (NM-265).

This module is the single owner of correction SQL, public ids, validation,
secret/size rejection, active-event proof, `(event_id, class_key)` idempotency,
and retention. Callers (MCP tool adapters, APIs, and tests) cross this seam
rather than writing SQL or duplicating validation rules.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import uuid4

from nm_core.db import connect, transaction

from . import redaction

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

MAX_SUMMARY_CHARS = 500
MAX_EXPECTED_CHARS = 500
MAX_CLASS_KEY_CHARS = 64
MAX_LIST_LIMIT = 200
CORRECTION_RETENTION = timedelta(days=365)

CLASS_KEY_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,63}$"
_CLASS_KEY_RE = re.compile(CLASS_KEY_PATTERN)
_OBSERVATION_FIELDS = frozenset(
    {"source", "area", "summary", "expected", "severity", "class_key"}
)

Source = Literal["operator_correction", "self_observed"]
Area = Literal["memory", "skill", "role", "prompt", "code", "workflow"]
Severity = Literal["low", "medium", "high", "critical"]
CorrectionState = Literal["pending", "linked", "resolved", "dismissed"]

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS improvement_corrections (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        public_id TEXT NOT NULL UNIQUE,
        source TEXT NOT NULL CHECK (source IN ('operator_correction', 'self_observed')),
        event_id TEXT,
        channel TEXT CHECK (channel IS NULL OR channel IN ('web', 'imessage', 'host', 'relay')),
        event_at TEXT,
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
            (source = 'operator_correction' AND confirmed = 1 AND event_id IS NOT NULL AND channel IN ('web', 'imessage') AND actor = 'operator')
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
)


class ImprovementError(Exception):
    """Refusal from the improvement store; messages never echo candidate text."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class ActiveEvent:
    """Host-supplied metadata for the event active when a tool runs."""

    event_id: str
    channel: str
    sent_at: str
    actor: str | None = None
    state: str = "running"

    @classmethod
    def from_delivery(cls, delivery) -> ActiveEvent:
        channel = delivery.channel
        actor = (
            "operator"
            if channel in OPERATOR_CHANNELS
            else "host"
            if channel == "host"
            else channel
        )
        return cls(
            event_id=delivery.id,
            channel=channel,
            sent_at=delivery.sent_at,
            actor=actor,
            state=delivery.state,
        )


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
    event_id: str | None
    channel: str | None
    event_at: str | None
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


def _coerce_active_event(active_event) -> ActiveEvent | None:
    if active_event is None:
        return None
    if isinstance(active_event, ActiveEvent):
        return active_event
    if all(
        hasattr(active_event, attr) for attr in ("id", "channel", "sent_at", "state")
    ):
        return ActiveEvent.from_delivery(active_event)
    raise ImprovementError("invalid_params", "invalid active event")


def _validate_active_provenance(
    source: Source, active: ActiveEvent | None
) -> tuple[str | None, str | None, str | None, str, bool]:
    """Return `(event_id, channel, event_at, actor, confirmed)` or refuse."""
    if source == "operator_correction":
        if active is None:
            raise ImprovementError(
                "no_active_event",
                "operator corrections require an active web or iMessage event",
            )
        if active.state not in ACTIVE_EVENT_STATES:
            raise ImprovementError(
                "no_active_event", "active event is no longer running"
            )
        if active.channel not in OPERATOR_CHANNELS:
            raise ImprovementError(
                "not_operator_event",
                "only an active web or iMessage event can record an operator correction",
            )
        if type(active.event_id) is not str or not 1 <= len(active.event_id) <= 128:
            raise ImprovementError("invalid_params", "invalid active event id")
        event_at = _parse_iso_utc(active.sent_at, "event_at")
        return active.event_id, active.channel, event_at, "operator", True

    if active is None:
        return None, None, None, "agent", False
    if active.state not in ACTIVE_EVENT_STATES:
        raise ImprovementError("no_active_event", "active event is no longer running")
    if active.channel not in ALLOWED_CHANNELS:
        raise ImprovementError("invalid_params", "unsupported active event channel")
    if type(active.event_id) is not str or not 1 <= len(active.event_id) <= 128:
        raise ImprovementError("invalid_params", "invalid active event id")
    event_at = _parse_iso_utc(active.sent_at, "event_at")
    return active.event_id, active.channel, event_at, "agent", False


def _ensure_schema(db) -> None:
    for statement in _SCHEMA:
        db.execute(statement)


def _table_exists(db) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='improvement_corrections'"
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


def _prune_db(db, *, at: datetime | None = None) -> int:
    if at is not None and (not isinstance(at, datetime) or at.tzinfo is None):
        raise ImprovementError("invalid_params", "timestamp must be timezone-aware")
    cutoff = _utc_now(
        (datetime.now(UTC) if at is None else at.astimezone(UTC)) - CORRECTION_RETENTION
    )
    return db.execute(
        """DELETE FROM improvement_corrections
        WHERE state IN ('resolved', 'dismissed')
          AND terminal_at IS NOT NULL
          AND terminal_at < ?""",
        (cutoff,),
    ).rowcount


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
    active_event=None,
    *,
    verify_active: bool = False,
    at: datetime | None = None,
) -> Correction:
    """Validate and record one correction observation.

    - Explicit operator corrections require an active web or iMessage event and
      are stored as confirmed with `actor="operator"`.
    - Self-observed records may originate in any active turn (including host
      turns) or with no active event, and are always unconfirmed with
      `actor="agent"`.
    - `(event_id, class_key)` is idempotent and returns the existing record.
    - Secret-like or oversized inputs raise `ImprovementError` and write nothing.
    """
    clean = _validate_observation(observation)
    active = _coerce_active_event(active_event)
    event_id, channel, event_at, actor, confirmed = _validate_active_provenance(
        clean.source, active
    )
    created_at = _utc_now(at)

    with closing(connect("agent")) as db, transaction(db, write=True):
        _ensure_schema(db)
        if verify_active and event_id is not None:
            row = db.execute(
                "SELECT id, channel, sent_at, state FROM main_thread_events WHERE id=?",
                (event_id,),
            ).fetchone()
            if row is None or row["state"] not in ACTIVE_EVENT_STATES:
                raise ImprovementError(
                    "no_active_event", "active event is no longer running"
                )
            db_channel = row["channel"]
            if (
                clean.source == "operator_correction"
                and db_channel not in OPERATOR_CHANNELS
            ):
                raise ImprovementError(
                    "not_operator_event",
                    "only an active web or iMessage event can record an operator correction",
                )
            if db_channel not in ALLOWED_CHANNELS:
                raise ImprovementError(
                    "invalid_params", "unsupported active event channel"
                )
            channel = db_channel
            event_at = _parse_iso_utc(row["sent_at"], "event_at")

        if event_id is not None:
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
    if state is not None and state not in CORRECTION_STATES:
        raise ImprovementError("invalid_params", "unsupported correction state")
    if source is not None and source not in SOURCES:
        raise ImprovementError("invalid_params", "unsupported correction source")
    if area is not None and area not in AREAS:
        raise ImprovementError("invalid_params", "unsupported correction area")
    if type(limit) is not int or not 1 <= limit <= MAX_LIST_LIMIT:
        raise ImprovementError(
            "invalid_params", f"limit must be between 1 and {MAX_LIST_LIMIT}"
        )
    if before is not None and (type(before) is not int or before < 1):
        raise ImprovementError("invalid_params", "invalid cursor")

    clauses = []
    params: list[object] = []
    if state is not None:
        clauses.append("state=?")
        params.append(state)
    if source is not None:
        clauses.append("source=?")
        params.append(source)
    if area is not None:
        clauses.append("area=?")
        params.append(area)
    if before is not None:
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
