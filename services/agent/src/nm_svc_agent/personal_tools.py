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

_OPAQUE_ID = {
    "type": "string",
    "pattern": r"^[A-Za-z0-9_-]{1,64}$",
    "description": "Opaque record identifier returned by person/commitment queries or writes.",
}
_VERSION = {
    "type": "integer",
    "minimum": 1,
    "maximum": pm.MAX_VERSION,
    "description": "Current record version for compare-and-set (read with get first; stale versions fail with conflict and read_after).",
}
_LIMIT = {
    "type": "integer",
    "minimum": 1,
    "maximum": pm.MCP_MAX_LIST_LIMIT,
    "default": pm.DEFAULT_LIST_LIMIT,
}
_OFFSET = {"type": "integer", "minimum": 0, "maximum": pm.MAX_OFFSET, "default": 0}
_NAME = {
    "type": "string",
    "minLength": 1,
    "maxLength": pm.MAX_DISPLAY_NAME_CHARS,
    "description": "Concise person name (clear person reference, not a sentence, raw quote, or contact value).",
}
_ALIASES = {
    "type": "array",
    "maxItems": pm.MAX_ALIASES,
    "items": {"type": "string", "minLength": 1, "maxLength": pm.MAX_ALIAS_CHARS},
    "description": "Optional stable aliases (up to 10); no contact values or raw text.",
}
_OPT_MONTH = {
    "type": ["integer", "null"],
    "minimum": 1,
    "maximum": 12,
    "description": "Explicit birthday month (1-12). Set or clear together with birthday_day.",
}
_OPT_DAY = {
    "type": ["integer", "null"],
    "minimum": 1,
    "maximum": 31,
    "description": "Explicit birthday day (1-31). Set or clear together with birthday_month.",
}
_OPT_YEAR = {
    "type": ["integer", "null"],
    "minimum": pm.MIN_BIRTHDAY_YEAR,
    "maximum": pm.MAX_BIRTHDAY_YEAR,
    "description": "Optional explicit birthday year (1900-2100). Never infer; set only when explicitly stated.",
}
_OPT_LAST_CONTACT = {
    "type": ["string", "null"],
    "description": "Explicitly reported contact with this person as a timezone-aware ISO-8601 timestamp (e.g. 2026-12-21T15:30:00Z). Never set from an operator message to the agent itself; last_contact_source is server-owned.",
}
_OPT_DUE_AT = {
    "type": ["string", "null"],
    "description": "Explicit commitment due timestamp as timezone-aware ISO-8601 (e.g. 2026-12-21T15:30:00Z). Omit when undated so the store sets default review_on instead of fabricating a deadline.",
}
_OPT_REVIEW_ON = {
    "type": ["string", "null"],
    "pattern": r"^\d{4}-\d{2}-\d{2}$",
    "description": "Calendar review date in YYYY-MM-DD format. Omit on undated create to use the default 7-day review_on.",
}
_OPT_CADENCE = {
    "type": ["integer", "null"],
    "minimum": pm.MIN_CONTACT_INTERVAL_DAYS,
    "maximum": pm.MAX_CONTACT_INTERVAL_DAYS,
    "description": "Opt-in contact cadence in days (7-730). Set only when explicitly requested by the operator; never infer.",
}
_DIRECTION = {
    "type": "string",
    "enum": sorted(pm.DIRECTIONS),
    "description": "Explicit promise direction: operator_to_person (operator promised this person) or person_to_operator (this person promised the operator). Never infer; ask if unclear.",
}
_SUMMARY = {
    "type": "string",
    "minLength": 1,
    "maxLength": pm.MAX_SUMMARY_CHARS,
    "description": "Concise normalized commitment summary (max 500 chars). Never copy raw source text or prohibited sensitive content.",
}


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
        "List structured people summaries (bounded default 20, max 30). Search by name or alias with q to check existing records or disambiguate before writing.",
        _schema(
            {
                "q": {
                    "type": "string",
                    "maxLength": pm.MAX_SEARCH_CHARS,
                    "description": "Case-insensitive substring search across display_name and aliases.",
                },
                "limit": _LIMIT,
                "offset": _OFFSET,
            }
        ),
    ),
    PERSON_GET: QueryAction(
        PERSON_GET,
        "Read one structured person record (with version and up to 20 active commitments) by opaque id or exact name/alias (provide id or name, not both). Fails with ambiguous_target when multiple people match name; ask the operator before writing. Use before CAS update/delete and to read back after a correction.",
        _schema({"id": _OPAQUE_ID, "name": _NAME}),
    ),
    COMMITMENT_LIST: QueryAction(
        COMMITMENT_LIST,
        "List structured commitments (default status=active, default limit 20, max 30). Filter by person_id or exact person_name (at most one; ambiguous person_name fails with ambiguous_target), status, explicit direction (operator_to_person or person_to_operator), due_before (aware ISO-8601), or review_before (YYYY-MM-DD).",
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
        "Read one structured commitment record (including version, direction, status, due_at/review_on, and server-owned provenance) by opaque id. Use before CAS update/complete/delete and to read back after a correction.",
        _schema({"id": _OPAQUE_ID}, ["id"]),
    ),
}

_NO_RAW_OR_SENSITIVE = (
    "Record explicit, unambiguous facts stated by the operator only; never infer "
    "relationship category, birthday year, due date, promise direction, contact "
    "cadence, or a person match. Never store raw source text, phone numbers, "
    "email addresses, postal addresses, exact locations, credentials, medical or "
    "financial facts, or sensitive third-party profiles."
)

ACTIONS = {
    PERSON_CREATE: WriteAction(
        PERSON_CREATE,
        "Create a structured person record for a clearly referenced person (not any capitalized token). Combine all structured fields learned in one statement into this single atomic write; provenance is server-owned. A message to the agent is never contact with another person. Returns the record and read_after=person.list. "
        + _NO_RAW_OR_SENSITIVE,
        _schema(
            {
                "display_name": _NAME,
                "aliases": _ALIASES,
                "birthday_month": _OPT_MONTH,
                "birthday_day": _OPT_DAY,
                "birthday_year": _OPT_YEAR,
                "last_contact_at": _OPT_LAST_CONTACT,
                "contact_interval_days": _OPT_CADENCE,
            },
            ["display_name"],
        ),
    ),
    PERSON_UPDATE: WriteAction(
        PERSON_UPDATE,
        "Atomically update all explicit fields changed for one person at expected_version (read with person.get first; stale versions fail with conflict and read_after=person.get). A message to the agent is never contact with another person; last_contact_source is server-owned. Read back with person.get after a correction and state the changed field(s). "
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
                "last_contact_at": _OPT_LAST_CONTACT,
                "contact_interval_days": _OPT_CADENCE,
            },
            ["id", "expected_version"],
        ),
    ),
    PERSON_DELETE: WriteAction(
        PERSON_DELETE,
        "Hard-delete an unambiguous structured person record and cascade its linked structured commitments at expected_version (read with person.get first; stale versions fail with conflict and read_after=person.get). Returns deleted_commitments, retained_stores, and retention_note: disclose to the operator that zeta memory entries and history, conversation transcripts, message outbox rows, activity traces, and older SQLite backups follow separate retention and are not erased.",
        _schema(
            {"id": _OPAQUE_ID, "expected_version": _VERSION}, ["id", "expected_version"]
        ),
    ),
    COMMITMENT_CREATE: WriteAction(
        COMMITMENT_CREATE,
        "Create an active commitment for one unambiguous existing person (provide person_id or exact person_name, not both; fails with ambiguous_target if multiple people match—ask before writing). Direction must be explicit: operator_to_person (operator promised them) or person_to_operator (they promised the operator). Omit due_at when undated so the store assigns default review_on instead of fabricating a deadline. Provenance (source_channel, source_event_id) is server-owned. Returns the record and read_after=commitment.list. "
        + _NO_RAW_OR_SENSITIVE,
        _schema(
            {
                "person_id": _OPAQUE_ID,
                "person_name": _NAME,
                "direction": _DIRECTION,
                "summary": _SUMMARY,
                "due_at": _OPT_DUE_AT,
                "review_on": _OPT_REVIEW_ON,
            },
            ["direction", "summary"],
        ),
    ),
    COMMITMENT_UPDATE: WriteAction(
        COMMITMENT_UPDATE,
        "Atomically update an active commitment's summary, explicit direction, due_at, review_on, snooze_days (mutually exclusive with review_on), or cancel it (status=canceled) at expected_version (read with commitment.get first; stale versions fail with conflict and read_after=commitment.get). Read back with commitment.get after a correction and state the changed field(s). "
        + _NO_RAW_OR_SENSITIVE,
        _schema(
            {
                "id": _OPAQUE_ID,
                "expected_version": _VERSION,
                "summary": _SUMMARY,
                "direction": _DIRECTION,
                "due_at": _OPT_DUE_AT,
                "review_on": _OPT_REVIEW_ON,
                "snooze_days": {
                    "type": "integer",
                    "minimum": pm.MIN_SNOOZE_DAYS,
                    "maximum": pm.MAX_SNOOZE_DAYS,
                    "description": "Days (1-365) to push review_on forward from today; mutually exclusive with review_on.",
                },
                "status": {
                    "type": "string",
                    "enum": ["canceled"],
                    "description": "Set to canceled to cancel an active commitment; use commitment.complete to mark completed.",
                },
            },
            ["id", "expected_version"],
        ),
    ),
    COMMITMENT_COMPLETE: WriteAction(
        COMMITMENT_COMPLETE,
        "Mark an active commitment completed at expected_version (read with commitment.get first; stale versions fail with conflict and read_after=commitment.get; non-active commitments fail with invalid_state). Returns the completed record and read_after=commitment.get.",
        _schema(
            {"id": _OPAQUE_ID, "expected_version": _VERSION}, ["id", "expected_version"]
        ),
    ),
    COMMITMENT_DELETE: WriteAction(
        COMMITMENT_DELETE,
        "Hard-delete a structured commitment record at expected_version (read with commitment.get first; stale versions fail with conflict and read_after=commitment.get). Returns retained_stores and retention_note: disclose to the operator that zeta memory entries and history, conversation transcripts, message outbox rows, activity traces, and older SQLite backups follow separate retention and are not erased.",
        _schema(
            {"id": _OPAQUE_ID, "expected_version": _VERSION}, ["id", "expected_version"]
        ),
    ),
}
