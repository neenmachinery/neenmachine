"""The agent's improvement write adapter: `improvement.record`.

Thin adapter over `improvements` shaped for `tools.HOST_ACTIONS` and the
audited `nm_write` dispatch seam in `zeta_client`. It rejects malformed JSON
shapes and forged host fields before dispatch, and forwards the active main
thread event supplied by the host into `improvements.record`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from . import improvements
from .registry import RegistryError

RECORD = "improvement.record"

DESCRIPTION = (
    "Record one normalized explicit operator correction (source=operator_correction, "
    "requires active web or iMessage event) or concrete self-observed failure "
    "(source=self_observed, requires active event, unconfirmed). Never pass raw "
    "transcripts, secrets, credentials, phone numbers, or locations."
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


@dataclass(frozen=True)
class ImprovementWrite:
    """A validated improvement write routed with the host's active event."""

    name: str
    read_after: str
    # Fixed enum + action name only: never echo candidate text into audit_events.
    summary: str
    _effect: Callable[..., dict]

    def run(self, active_event=None, *, verify_active: bool = False) -> dict:
        try:
            return self._effect(active_event, verify_active=verify_active)
        except improvements.ImprovementError as exc:
            return {"error": exc.code, "detail": str(exc)}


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

    def effect(active_event=None, *, verify_active: bool = False) -> dict:
        stored = improvements.record(
            value.to_observation(), active_event, verify_active=verify_active
        )
        return stored.receipt()

    return ImprovementWrite(
        RECORD,
        "",
        f"Record {value.source} observation ({RECORD})",
        effect,
    )


@dataclass(frozen=True)
class Action:
    """One host action, shaped like the entries in `tools.HOST_ACTIONS`."""

    prepare: Callable[[object], ImprovementWrite]
    DESCRIPTION: str
    SCHEMA: dict


ACTIONS = {
    RECORD: Action(_prepare_record, DESCRIPTION, SCHEMA),
}
