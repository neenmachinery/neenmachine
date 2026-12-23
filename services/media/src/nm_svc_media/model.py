"""Domain vocabulary, validation helpers, and typed HTTP response models for media."""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict

CANDIDATE_STATES: tuple[str, ...] = (
    "observing",
    "matching",
    "review",
    "queued",
    "staging",
    "publishing",
    "imported",
    "blocked_space",
    "conflict",
    "failed",
)
ACTIVE_CANDIDATE_STATES: frozenset[str] = frozenset(
    {
        "observing",
        "matching",
        "review",
        "queued",
        "staging",
        "publishing",
        "blocked_space",
    }
)
TERMINAL_CANDIDATE_STATES: frozenset[str] = frozenset(
    {"imported", "conflict", "failed"}
)

CANDIDATE_LOCATIONS: tuple[str, ...] = (
    "incoming",
    "staging",
    "review",
    "movies",
)
CANDIDATE_FILE_KINDS: tuple[str, ...] = ("video", "subtitle")
CAPTURE_PHASES: tuple[str, ...] = ("source", "captured")
PLAN_PHASES: tuple[str, ...] = (
    "planned",
    "capturing",
    "captured",
    "prepared",
    "published",
)
REVIEW_REASONS: tuple[str, ...] = (
    "title_missing",
    "year_missing",
    "no_match",
    "ambiguous_match",
    "metadata_unavailable",
    "name_collision",
    "space_reserve",
    "source_changed",
    "move_failed",
)
OUTBOX_KINDS: tuple[str, ...] = ("jellyfin_refresh", "timeline_post")
OUTBOX_STATES: tuple[str, ...] = ("pending", "delivered")

EXTERNAL_COPY_NOTICE = (
    "The importer stops below the reserve. "
    "Copies made outside the importer can still fill this disk."
)

ReadinessState = Literal["ready", "warning", "blocked", "degraded"]
RootReadiness = Literal["ready", "blocked"]
CapacityState = Literal["ready", "warning", "blocked", "unknown"]
JellyfinReachability = Literal[
    "reachable",
    "unreachable",
    "auth_failed",
    "unconfigured",
    "misconfigured",
]
CredentialState = Literal["configured", "missing", "invalid"]

_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class MediaError(Exception):
    """Base domain error for the media service."""

    def __init__(self, code: str, detail: str, *, status: int = 400) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.status = status


class SchemaError(MediaError):
    """Raised when media SQLite schema initialization or verification fails."""

    def __init__(self, detail: str) -> None:
        super().__init__("schema_error", detail, status=500)


class ValidationError(MediaError):
    """Raised on invalid domain values or root-relative paths."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(code, detail, status=422)


class NotFoundError(MediaError):
    """Raised when a candidate or import record does not exist."""

    def __init__(self, code: str = "not_found", detail: str = "Not found.") -> None:
        super().__init__(code, detail, status=404)


class ConflictError(MediaError):
    """Raised on active dedupe or version compare-and-set conflicts."""

    def __init__(self, code: str = "conflict", detail: str = "Conflict.") -> None:
        super().__init__(code, detail, status=409)


def validate_hex32_id(value: str) -> str:
    if not isinstance(value, str) or _HEX32_RE.fullmatch(value) is None:
        raise ValidationError(
            "invalid_id", "Identifier must be 32 lowercase hex chars."
        )
    return value


def validate_sha256(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise ValidationError(
            "invalid_sha256", "SHA-256 must be 64 lowercase hex chars."
        )
    return value


def validate_relpath(relpath: str) -> str:
    """Validate a normalized root-relative POSIX path without leading slash or traversal."""
    if not isinstance(relpath, str) or not relpath:
        raise ValidationError("invalid_relpath", "Relative path is required.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in relpath):
        raise ValidationError(
            "invalid_relpath", "Relative path contains control chars."
        )
    if relpath.startswith("/") or "\\" in relpath or "//" in relpath:
        raise ValidationError(
            "invalid_relpath", "Relative path must be root-relative POSIX."
        )
    normalized = posixpath.normpath(relpath)
    if normalized != relpath or normalized in {".", ".."}:
        raise ValidationError("invalid_relpath", "Relative path must be normalized.")
    parts = normalized.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValidationError(
            "invalid_relpath", "Relative path contains invalid segments."
        )
    return normalized


def validate_basename(name: str | None) -> str | None:
    if name is None:
        return None
    if not isinstance(name, str) or not name or "/" in name or "\\" in name:
        raise ValidationError(
            "invalid_basename", "Basename must be a single path component."
        )
    if name in {".", ".."} or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ValidationError(
            "invalid_basename", "Basename contains invalid characters."
        )
    return name


@dataclass(frozen=True, slots=True)
class CandidateFileInput:
    """Input describing one observed file belonging to a candidate."""

    kind: Literal["video", "subtitle"]
    current_relpath: str
    source_dev: int
    source_ino: int
    size: int
    mtime_ns: int
    sha256: str | None = None
    capture_phase: Literal["source", "captured"] = "source"
    source_relpath: str | None = None
    dest_basename: str | None = None


@dataclass(frozen=True, slots=True)
class CandidateFileRecord:
    candidate_id: str
    kind: str
    current_relpath: str
    source_dev: int
    source_ino: int
    size: int
    mtime_ns: int
    sha256: str | None
    capture_phase: str
    is_active: bool
    source_relpath: str | None
    dest_basename: str | None


@dataclass(frozen=True, slots=True)
class CandidateRecord:
    id: str
    state: str
    location: str
    source_relpath: str
    parsed_title: str | None
    parsed_year: int | None
    proposed_title: str | None
    proposed_year: int | None
    review_reason: str | None
    version: int
    first_seen_at: str
    stable_since: str | None
    updated_at: str
    files: tuple[CandidateFileRecord, ...] = ()


@dataclass(frozen=True, slots=True)
class StorageStatusSummary:
    candidate_counts: dict[str, int]
    pending_deliveries: int
    oldest_pending_delivery_at: str | None


class HealthResponse(BaseModel):
    """Typed HTTP 200 liveness/readiness/capacity summary for /media/healthz.

    Never exposes secrets, absolute paths, volume UUIDs, API origins, or private URLs.
    """

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"]
    readiness: ReadinessState
    capacity: CapacityState
    reasons: list[str]


class RootStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    readiness: RootReadiness
    reason: str | None = None
    layout_verified: bool


class CapacityStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: CapacityState
    free_bytes: int | None
    reserve_bytes: int | None
    warning_bytes: int | None
    headroom_bytes: int | None
    external_copy_notice: str = EXTERNAL_COPY_NOTICE


class JellyfinStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: JellyfinReachability
    reason: str | None = None
    api_key_configured: bool
    web_url: str | None
    web_url_state: CredentialState


class DeliveryStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pending_count: int
    oldest_pending_at: str | None


class StatusResponse(BaseModel):
    """Read-only status response for /media/api/status.

    Returns the validated NM_JELLYFIN_WEB_URL only as the operator-facing external
    link for the authenticated same-origin /media UI. Never includes secrets,
    absolute paths, volume UUIDs, or NM_JELLYFIN_API_ORIGIN.
    """

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"]
    readiness: ReadinessState
    reasons: list[str]
    root: RootStatusResponse
    capacity: CapacityStatusResponse
    jellyfin: JellyfinStatusResponse
    candidate_counts: dict[str, int]
    delivery: DeliveryStatusResponse
