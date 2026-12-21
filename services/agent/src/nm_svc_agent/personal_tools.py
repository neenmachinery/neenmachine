"""MCP host query and write adapters for the personal manager (NM-267).

All validation, SQLite transactions, compare-and-set checks, and cascade rules
live in `personal_manager`. This module only declares the closed MCP parameter
schemas, fixed content-free audit summaries, and read-after hints.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from nm_core.db import DatabaseBusy

from . import personal_manager as pm
from .registry import RegistryError

PERSON_LIST = "person.list"
PERSON_GET = "person.get"
PERSON_CREATE = "person.create"
PERSON_UPDATE = "person.update"
PERSON_DELETE = "person.delete"

COMMITMENT_LIST = "commitment.list"
COMMITMENT_GET = "commitment.get"
COMMITMENT_CREATE = "commitment.create"
COMMITMENT_UPDATE = "commitment.update"
COMMITMENT_COMPLETE = "commitment.complete"
COMMITMENT_DELETE = "commitment.delete"

# Fixed content-free audit summaries: never include names, aliases, dates, or summaries.
AUDIT_SUMMARIES = {
    PERSON_CREATE: "Create person record (person.create)",
    PERSON_UPDATE: "Update person record (person.update)",
    PERSON_DELETE: "Delete person record (person.delete)",
    COMMITMENT_CREATE: "Create commitment record (commitment.create)",
    COMMITMENT_UPDATE: "Update commitment record (commitment.update)",
    COMMITMENT_COMPLETE: "Complete commitment record (commitment.complete)",
    COMMITMENT_DELETE: "Delete commitment record (commitment.delete)",
}

READ_AFTER = {
    PERSON_CREATE: PERSON_LIST,
    PERSON_UPDATE: PERSON_GET,
    PERSON_DELETE: PERSON_GET,
    COMMITMENT_CREATE: COMMITMENT_LIST,
    COMMITMENT_UPDATE: COMMITMENT_GET,
    COMMITMENT_COMPLETE: COMMITMENT_GET,
    COMMITMENT_DELETE: COMMITMENT_GET,
}

_OPAQUE_ID = {"type": "string", "pattern": r"^[A-Za-z0-9_-]{1,64}$"}
_VERSION = {"type": "integer", "minimum": 1, "maximum": pm.MAX_VERSION}
_LIMIT = {
    "type": "integer",
    "minimum": 1,
    "maximum": pm.MCP_MAX_LIST_LIMIT,
    "default": pm.DEFAULT_LIST_LIMIT,
}
_OFFSET = {"type": "integer", "minimum": 0, "maximum": pm.MAX_OFFSET, "default": 0}
_NAME = {"type": "string", "minLength": 1, "maxLength": pm.MAX_DISPLAY_NAME_CHARS}
_ALIASES = {
    "type": "array",
    "maxItems": pm.MAX_ALIASES,
    "items": {"type": "string", "minLength": 1, "maxLength": pm.MAX_ALIAS_CHARS},
}
_OPT_MONTH = {"type": ["integer", "null"], "minimum": 1, "maximum": 12}
_OPT_DAY = {"type": ["integer", "null"], "minimum": 1, "maximum": 31}
_OPT_YEAR = {
    "type": ["integer", "null"],
    "minimum": pm.MIN_BIRTHDAY_YEAR,
    "maximum": pm.MAX_BIRTHDAY_YEAR,
}
_OPT_TIMESTAMP = {
    "type": ["string", "null"],
    "description": "Timezone-aware ISO-8601 timestamp (e.g. 2026-12-21T15:30:00Z).",
}
_OPT_DATE = {
    "type": ["string", "null"],
    "pattern": r"^\d{4}-\d{2}-\d{2}$",
    "description": "Calendar date in YYYY-MM-DD format.",
}
_OPT_CADENCE = {
    "type": ["integer", "null"],
    "minimum": pm.MIN_CONTACT_INTERVAL_DAYS,
    "maximum": pm.MAX_CONTACT_INTERVAL_DAYS,
}
_DIRECTION = {"type": "string", "enum": sorted(pm.DIRECTIONS)}
_SUMMARY = {"type": "string", "minLength": 1, "maxLength": pm.MAX_SUMMARY_CHARS}


def _schema(properties: dict[str, Any], required: Sequence[str] = ()) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": sorted(required),
        "additionalProperties": False,
    }


@dataclass(frozen=True)
class PersonalWrite:
    """Validated personal-manager write, counterpart of `watch_tools.WatchWrite`."""

    name: str
    read_after: str
    summary: str
    _prepared: pm.PreparedChange

    def run(
        self,
        *,
        source_channel: str = "operator",
        source_event_id: str | None = None,
    ) -> dict[str, Any]:
        try:
            result = pm.apply_change(
                self._prepared,
                source_channel=source_channel,
                source_event_id=source_event_id,
            )
        except pm.PersonalManagerError as exc:
            error: dict[str, Any] = {"error": exc.code, "detail": exc.detail}
            if exc.code == "conflict":
                error["read_after"] = self.read_after
            return error
        except DatabaseBusy as exc:
            return {
                "error": "database_busy",
                "detail": str(exc),
                "read_after": self.read_after,
            }
        return result | {"read_after": self.read_after}


@dataclass(frozen=True)
class QueryAction:
    """One host query, shaped for `tools.HOST_QUERIES`."""

    name: str
    DESCRIPTION: str
    SCHEMA: dict[str, Any]

    def run(self, params: Any) -> dict[str, Any]:
        if type(params) is not dict or "op" in params:
            raise RegistryError("invalid_params", self.name)
        try:
            return pm.query(
                {"op": self.name, **params}, max_limit=pm.MCP_MAX_LIST_LIMIT
            )
        except pm.PersonalManagerError as exc:
            if exc.code == "invalid_params":
                raise RegistryError(
                    "invalid_params", self.name, issues=exc.issues, detail=exc.detail
                ) from None
            return {"error": exc.code, "detail": exc.detail}
        except DatabaseBusy as exc:
            return {"error": "database_busy", "detail": str(exc)}


@dataclass(frozen=True)
class WriteAction:
    """One host write, shaped like the modules in `tools.HOST_ACTIONS`."""

    name: str
    DESCRIPTION: str
    SCHEMA: dict[str, Any]

    def prepare(self, params: Any) -> PersonalWrite:
        if type(params) is not dict or "op" in params:
            raise RegistryError("invalid_params", self.name)
        try:
            prepared = pm.prepare_change({"op": self.name, **params})
        except pm.PersonalManagerError as exc:
            raise RegistryError(
                exc.code, self.name, issues=exc.issues, detail=exc.detail
            ) from None
        return PersonalWrite(
            name=self.name,
            read_after=READ_AFTER[self.name],
            summary=AUDIT_SUMMARIES[self.name],
            _prepared=prepared,
        )


QUERIES = {
    PERSON_LIST: QueryAction(
        PERSON_LIST,
        "List structured people summaries (bounded default 20, max 30). Search by name or alias with q.",
        _schema(
            {
                "q": {"type": "string", "maxLength": pm.MAX_SEARCH_CHARS},
                "limit": _LIMIT,
                "offset": _OFFSET,
            }
        ),
    ),
    PERSON_GET: QueryAction(
        PERSON_GET,
        "Read one structured person record and bounded active commitments by opaque id or exact name/alias. Fails with ambiguous_target when multiple people match name.",
        _schema({"id": _OPAQUE_ID, "name": _NAME}),
    ),
    COMMITMENT_LIST: QueryAction(
        COMMITMENT_LIST,
        "List structured commitments (default active, limit 20, max 30). Filter by person_id or exact person_name, status, direction, due_before (aware ISO-8601), or review_before (YYYY-MM-DD).",
        _schema(
            {
                "person_id": _OPAQUE_ID,
                "person_name": _NAME,
                "status": {
                    "type": "string",
                    "enum": sorted(pm.LIST_STATUSES),
                    "default": "active",
                },
                "direction": _DIRECTION,
                "due_before": {
                    "type": "string",
                    "description": "Aware ISO-8601 timestamp upper bound on due_at.",
                },
                "review_before": {
                    "type": "string",
                    "pattern": r"^\d{4}-\d{2}-\d{2}$",
                    "description": "YYYY-MM-DD upper bound on review_on.",
                },
                "limit": _LIMIT,
                "offset": _OFFSET,
            }
        ),
    ),
    COMMITMENT_GET: QueryAction(
        COMMITMENT_GET,
        "Read one structured commitment record by opaque id.",
        _schema({"id": _OPAQUE_ID}, ["id"]),
    ),
}

_NO_RAW_OR_SENSITIVE = (
    "Record explicit, unambiguous facts only. Never infer facts or store raw "
    "source text, phone numbers, email addresses, postal addresses, locations, "
    "credentials, or sensitive personal profiles."
)

ACTIONS = {
    PERSON_CREATE: WriteAction(
        PERSON_CREATE,
        "Create a structured person record. " + _NO_RAW_OR_SENSITIVE,
        _schema(
            {
                "display_name": _NAME,
                "aliases": _ALIASES,
                "birthday_month": _OPT_MONTH,
                "birthday_day": _OPT_DAY,
                "birthday_year": _OPT_YEAR,
                "last_contact_at": _OPT_TIMESTAMP,
                "contact_interval_days": _OPT_CADENCE,
            },
            ["display_name"],
        ),
    ),
    PERSON_UPDATE: WriteAction(
        PERSON_UPDATE,
        "Update explicit fields on a person at expected_version (read with person.get). "
        + _NO_RAW_OR_SENSITIVE,
        _schema(
            {
                "id": _OPAQUE_ID,
                "expected_version": _VERSION,
                "display_name": _NAME,
                "aliases": _ALIASES,
                "birthday_month": _OPT_MONTH,
                "birthday_day": _OPT_DAY,
                "birthday_year": _OPT_YEAR,
                "last_contact_at": _OPT_TIMESTAMP,
                "contact_interval_days": _OPT_CADENCE,
            },
            ["id", "expected_version"],
        ),
    ),
    PERSON_DELETE: WriteAction(
        PERSON_DELETE,
        "Hard-delete a structured person record and cascade its commitments at expected_version. Does not erase zeta memory history, transcripts, outbox rows, activity traces, or backups.",
        _schema(
            {"id": _OPAQUE_ID, "expected_version": _VERSION}, ["id", "expected_version"]
        ),
    ),
    COMMITMENT_CREATE: WriteAction(
        COMMITMENT_CREATE,
        "Create an active commitment (operator_to_person or person_to_operator) for one existing person (person_id or exact person_name). Undated commitments default review_on instead of fabricating due_at. "
        + _NO_RAW_OR_SENSITIVE,
        _schema(
            {
                "person_id": _OPAQUE_ID,
                "person_name": _NAME,
                "direction": _DIRECTION,
                "summary": _SUMMARY,
                "due_at": _OPT_TIMESTAMP,
                "review_on": _OPT_DATE,
            },
            ["direction", "summary"],
        ),
    ),
    COMMITMENT_UPDATE: WriteAction(
        COMMITMENT_UPDATE,
        "Update an active commitment's summary, direction, due_at, review_on, snooze_days, or cancel it (status=canceled) at expected_version (read with commitment.get). "
        + _NO_RAW_OR_SENSITIVE,
        _schema(
            {
                "id": _OPAQUE_ID,
                "expected_version": _VERSION,
                "summary": _SUMMARY,
                "direction": _DIRECTION,
                "due_at": _OPT_TIMESTAMP,
                "review_on": _OPT_DATE,
                "snooze_days": {
                    "type": "integer",
                    "minimum": pm.MIN_SNOOZE_DAYS,
                    "maximum": pm.MAX_SNOOZE_DAYS,
                },
                "status": {"type": "string", "enum": ["canceled"]},
            },
            ["id", "expected_version"],
        ),
    ),
    COMMITMENT_COMPLETE: WriteAction(
        COMMITMENT_COMPLETE,
        "Mark an active commitment completed at expected_version (read with commitment.get).",
        _schema(
            {"id": _OPAQUE_ID, "expected_version": _VERSION}, ["id", "expected_version"]
        ),
    ),
    COMMITMENT_DELETE: WriteAction(
        COMMITMENT_DELETE,
        "Hard-delete a structured commitment record at expected_version. Does not erase zeta memory history, transcripts, outbox rows, activity traces, or backups.",
        _schema(
            {"id": _OPAQUE_ID, "expected_version": _VERSION}, ["id", "expected_version"]
        ),
    ),
}
