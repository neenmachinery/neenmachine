"""The agent's improvement write adapters: `improvement.record`, `improvement.propose`,
`improvement.approve`, and `improvement.rollback`.

Thin adapter over `improvements` shaped for `tools.HOST_ACTIONS` and the
audited `nm_write` dispatch seam in `zeta_client`. It rejects malformed JSON
shapes and forged host fields before dispatch, and forwards the active main
thread event supplied by the host into `improvements`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from nm_core.db import DatabaseBusy
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import automations, improvements
from .registry import RegistryError

RECORD = "improvement.record"
PROPOSE = "improvement.propose"
APPROVE = "improvement.approve"
ROLLBACK = "improvement.rollback"

DESCRIPTION = (
    "Record one normalized explicit operator correction (source=operator_correction, "
    "requires active web or iMessage event) or concrete self-observed failure "
    "(source=self_observed, requires active event, unconfirmed). Never pass raw "
    "transcripts, secrets, credentials, phone numbers, or locations."
)

PROPOSE_DESCRIPTION = (
    "Record one inert self-improvement proposal batch for a scheduled or on-demand "
    "review turn. Use exactly the groups from improvement.review (max 5 proposals, "
    "max 2 per target kind, duplicates combined, "
    "active-proposal corrections excluded, overflow stays pending). Never applies "
    "changes or texts directly; returns exact inert approval commands only for "
    "stored pending proposal revisions."
)

APPROVE_DESCRIPTION = (
    "Verify and apply one exact standalone operator approval command "
    "(`approve IMP-<id> r<revision>`) from the active web or iMessage event for a "
    "current pending (or retryable pre-write blocked) memory, skill, role, or prompt proposal. "
    "Takes empty `{}` params; the host derives the proposal id and revision exclusively "
    "from the verified active event text and applies the change through zeta serve "
    "(memory CAS, the home skill or role brief, or the learned prompt part, each with its "
    "exact base revision). For a code proposal the host itself starts one worker that "
    "opens one PR, then a fresh reviewer of its exact head; never spawn, push, or merge "
    "for it yourself. Merging is the operator's, on GitHub."
)

ROLLBACK_DESCRIPTION = (
    "Roll back one applied skill, role, or prompt proposal on an exact standalone operator "
    "command (`rollback IMP-<id>`) from the active web or iMessage event. Takes empty "
    "`{}` params; the host restores the exact saved before document (or removes a "
    "created file) only while the installed revision is the one the proposal applied."
)

SCHEMA = {
    "type": "object",
    "properties": {
        "source": {"type": "string", "enum": list(improvements.SOURCES)},
        "area": {"type": "string", "enum": list(improvements.AREAS)},
        "summary": {
            "type": "string",
            "minLength": 1,
            "maxLength": improvements.MAX_SUMMARY_CHARS,
        },
        "expected": {
            "type": "string",
            "minLength": 1,
            "maxLength": improvements.MAX_EXPECTED_CHARS,
        },
        "severity": {"type": "string", "enum": list(improvements.SEVERITIES)},
        "class_key": {
            "type": "string",
            "minLength": 1,
            "maxLength": improvements.MAX_CLASS_KEY_CHARS,
            "pattern": improvements.CLASS_KEY_PATTERN,
        },
    },
    "required": ["source", "area", "summary", "expected", "severity", "class_key"],
    "additionalProperties": False,
}

PROPOSE_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "maxLength": improvements.MAX_BATCH_SUMMARY_CHARS,
        },
        "proposals": {
            "type": "array",
            "maxItems": improvements.MAX_BATCH_PROPOSALS,
            "items": {
                "type": "object",
                "properties": {
                    "target_kind": {
                        "type": "string",
                        "enum": list(improvements.TARGET_KINDS),
                    },
                    "target_name": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": improvements.MAX_TARGET_NAME_CHARS,
                    },
                    "title": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": improvements.MAX_TITLE_CHARS,
                    },
                    "rationale": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": improvements.MAX_RATIONALE_CHARS,
                    },
                    "correction_ids": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": improvements.MAX_EVIDENCE_ITEMS,
                        "items": {
                            "type": "string",
                            "pattern": improvements.CORRECTION_ID_PATTERN,
                        },
                    },
                    "after_document": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": improvements.MAX_DOCUMENT_BYTES,
                    },
                    "expected_benefit": {
                        "type": "string",
                        "maxLength": improvements.MAX_EXPECTED_BENEFIT_CHARS,
                    },
                    "before_document": {
                        "type": ["string", "null"],
                        "maxLength": improvements.MAX_DOCUMENT_BYTES,
                    },
                    "diff": {
                        "type": ["string", "null"],
                        "maxLength": improvements.MAX_DIFF_BYTES,
                    },
                    "base_revision": {
                        "type": ["string", "null"],
                        "maxLength": improvements.MAX_BASE_REVISION_CHARS,
                    },
                    "risk": {"type": "string", "enum": list(improvements.RISKS)},
                    "risk_notes": {
                        "type": "string",
                        "maxLength": improvements.MAX_RISK_NOTES_CHARS,
                    },
                    "checks": {
                        "type": "array",
                        "maxItems": improvements.MAX_CHECKS_ITEMS,
                        "items": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": improvements.MAX_CHECK_TEXT_CHARS,
                        },
                    },
                    "rollback_plan": {
                        "type": "string",
                        "maxLength": improvements.MAX_ROLLBACK_PLAN_CHARS,
                    },
                },
                "required": [
                    "target_kind",
                    "target_name",
                    "title",
                    "rationale",
                    "correction_ids",
                    "after_document",
                ],
                "additionalProperties": False,
            },
        },
    },
    "required": ["proposals"],
    "additionalProperties": False,
}

APPROVE_SCHEMA = {
    "type": "object",
    "properties": {},
    "required": [],
    "additionalProperties": False,
}
ROLLBACK_SCHEMA = APPROVE_SCHEMA


class RecordParams(BaseModel):
    """Strict input shape; size, pattern, and secret rules live in `improvements`
    so every refusal is audited through the write path."""

    model_config = ConfigDict(extra="forbid", strict=True)

    source: Literal[improvements.SOURCES]
    area: Literal[improvements.AREAS]
    summary: str
    expected: str
    severity: Literal[improvements.SEVERITIES]
    class_key: str

    def to_observation(self) -> improvements.Observation:
        return improvements.Observation(
            source=self.source,
            area=self.area,
            summary=self.summary,
            expected=self.expected,
            severity=self.severity,
            class_key=self.class_key,
        )


class ProposalDraftParams(BaseModel):
    """Strict inert proposal shape; host owns ids, state, hashes, and approval commands."""

    model_config = ConfigDict(extra="forbid", strict=True)

    target_kind: Literal[improvements.TARGET_KINDS]
    target_name: str
    title: str
    rationale: str
    correction_ids: list[str]
    after_document: str
    expected_benefit: str = ""
    before_document: str | None = None
    diff: str | None = None
    base_revision: str | None = None
    risk: Literal[improvements.RISKS] = "low"
    risk_notes: str = ""
    checks: list[str] = Field(default_factory=list)
    rollback_plan: str = ""

    def to_draft(self) -> improvements.ProposalDraft:
        return improvements.ProposalDraft(
            target_kind=self.target_kind,
            target_name=self.target_name,
            title=self.title,
            rationale=self.rationale,
            correction_ids=tuple(self.correction_ids),
            after_document=self.after_document,
            expected_benefit=self.expected_benefit,
            before_document=self.before_document,
            diff=self.diff,
            base_revision=self.base_revision,
            risk=self.risk,
            risk_notes=self.risk_notes,
            checks=tuple(self.checks),
            rollback_plan=self.rollback_plan,
        )


class ProposeParams(BaseModel):
    """Strict batch proposal input shape; size, pattern, and secret rules live
    in `improvements` so every domain refusal is audited through the write path."""

    model_config = ConfigDict(extra="forbid", strict=True)

    summary: str = ""
    proposals: list[ProposalDraftParams]


class ApproveParams(BaseModel):
    """Empty closed input shape: host derives proposal id and revision solely
    from the verified active operator event text (zero duplicate authority)."""

    model_config = ConfigDict(extra="forbid", strict=True)


@dataclass(frozen=True)
class ImprovementWrite:
    """A validated improvement write routed with the host's active event."""

    name: str
    read_after: str
    # Fixed enum + action name only: never echo candidate text into audit_events.
    summary: str
    _effect: Callable[..., dict]

    def run(self, active_event=None) -> dict:
        try:
            return self._effect(active_event)
        except improvements.ImprovementError as exc:
            return {"error": exc.code, "detail": str(exc)}
        except DatabaseBusy as exc:
            return {
                "error": "database_busy",
                "detail": str(exc),
                "read_after": self.read_after,
            }


@dataclass(frozen=True)
class ImprovementAsyncWrite:
    """An async improvement write routed with the active event, the Memory and
    library clients, and the audit id."""

    name: str
    read_after: str
    summary: str
    _effect: Callable[..., object]

    async def run(
        self,
        active_event=None,
        memory_client=None,
        library_client=None,
        *,
        audit_id=None,
        code_engine=False,
    ) -> dict:
        try:
            return await self._effect(
                active_event,
                memory_client,
                library_client,
                audit_id=audit_id,
                code_engine=code_engine,
            )
        except improvements.ImprovementError as exc:
            return {"error": exc.code, "detail": str(exc)}
        except DatabaseBusy as exc:
            return {
                "error": "database_busy",
                "detail": str(exc),
                "read_after": self.read_after,
            }


def _issues(exc: ValidationError):
    return [
        {
            "path": ("params" + "".join(f".{p}" for p in item["loc"]))[:96],
            "message": item["msg"][:160],
        }
        for item in exc.errors(
            include_url=False, include_context=False, include_input=False
        )[:8]
    ]


def _prepare_record(params) -> ImprovementWrite:
    try:
        value = RecordParams.model_validate(params)
    except ValidationError as exc:
        raise RegistryError("invalid_params", RECORD, _issues(exc)) from None

    def effect(active_event=None) -> dict:
        stored = improvements.record(value.to_observation(), active_event)
        return stored.receipt()

    return ImprovementWrite(
        RECORD,
        "",
        f"Record {value.source} observation ({RECORD})",
        effect,
    )


def _batch_receipt(batch: dict[str, object]) -> dict[str, object]:
    """Compact tool receipt with ids, state, and exact inert commands only."""
    return {
        "id": batch["id"],
        "seq": batch["seq"],
        "slot": batch["slot"],
        "trigger_kind": batch["trigger_kind"],
        "created": batch["created"],
        "delivery_state": batch["delivery_state"],
        "activity_event_id": batch["activity_event_id"],
        "watch_hit_id": batch["watch_hit_id"],
        "main_event_id": batch["main_event_id"],
        "actionable_count": batch["actionable_count"],
        "overflow_count": batch["overflow_count"],
        "excluded_count": batch["excluded_count"],
        "combined_duplicates": batch["combined_duplicates"],
        "created_at": batch["created_at"],
        "message_text": (
            improvements.delivery_text(batch)
            if batch["delivery_state"] == "pending"
            else None
        ),
        "items": [
            {
                key: item[key]
                for key in (
                    "proposal_id",
                    "proposal_revision",
                    "target_kind",
                    "state",
                    "approval_command",
                )
            }
            for item in batch["items"]
        ],
    }


def _prepare_propose(params) -> ImprovementWrite:
    try:
        value = ProposeParams.model_validate(params)
    except ValidationError as exc:
        raise RegistryError("invalid_params", PROPOSE, _issues(exc)) from None

    drafts = [item.to_draft() for item in value.proposals]

    def effect(active_event=None) -> dict:
        batch = improvements.prepare_batch(
            drafts,
            active_event,
            summary=value.summary,
            emit_activity=automations.emit_activity_event,
        )
        return _batch_receipt(batch)

    return ImprovementWrite(
        PROPOSE,
        "improvement.batch",
        f"Propose inert improvement batch ({PROPOSE})",
        effect,
    )


def _prepare_approve(params) -> ImprovementAsyncWrite:
    try:
        ApproveParams.model_validate(params)
    except ValidationError as exc:
        raise RegistryError("invalid_params", APPROVE, _issues(exc)) from None

    async def effect(
        active_event=None,
        memory_client=None,
        library_client=None,
        *,
        audit_id=None,
        code_engine=False,
    ) -> dict:
        return await improvements.approve_proposal(
            active_event,
            memory_client,
            library_client,
            audit_id=audit_id,
            emit_activity=automations.emit_activity_event,
            code_engine=code_engine,
        )

    return ImprovementAsyncWrite(
        APPROVE,
        "improvement.get",
        f"Approve improvement proposal ({APPROVE})",
        effect,
    )


def _prepare_rollback(params) -> ImprovementAsyncWrite:
    try:
        ApproveParams.model_validate(params)
    except ValidationError as exc:
        raise RegistryError("invalid_params", ROLLBACK, _issues(exc)) from None

    async def effect(
        active_event=None,
        memory_client=None,
        library_client=None,
        *,
        audit_id=None,
        code_engine=False,
    ) -> dict:
        return await improvements.rollback_proposal(
            library_client,
            active_event,
            audit_id=audit_id,
            emit_activity=automations.emit_activity_event,
        )

    return ImprovementAsyncWrite(
        ROLLBACK,
        "improvement.get",
        f"Roll back improvement proposal ({ROLLBACK})",
        effect,
    )


@dataclass(frozen=True)
class Action:
    """One host action, shaped like the entries in `tools.HOST_ACTIONS`."""

    prepare: Callable[[object], ImprovementWrite | ImprovementAsyncWrite]
    DESCRIPTION: str
    SCHEMA: dict


ACTIONS = {
    RECORD: Action(_prepare_record, DESCRIPTION, SCHEMA),
    PROPOSE: Action(_prepare_propose, PROPOSE_DESCRIPTION, PROPOSE_SCHEMA),
    APPROVE: Action(_prepare_approve, APPROVE_DESCRIPTION, APPROVE_SCHEMA),
    ROLLBACK: Action(_prepare_rollback, ROLLBACK_DESCRIPTION, ROLLBACK_SCHEMA),
}
