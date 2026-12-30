"""Domain vocabulary, validation helpers, and typed HTTP response models for media."""

from __future__ import annotations

import posixpath
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, StrictInt, StrictStr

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
ACTIONABLE_CANDIDATE_STATES: tuple[str, ...] = (
    "review",
    "queued",
    "blocked_space",
    "conflict",
)
DEFAULT_CANDIDATE_LIST_LIMIT = 50
MAX_CANDIDATE_LIST_LIMIT = 100
MAX_CANDIDATE_LIST_OFFSET = 10_000
MAX_DETAIL_FILES = 32
MAX_DISPLAY_NAME_CHARS = 255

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
OUTBOX_ERROR_CODES: frozenset[str] = frozenset(
    {
        "destination_mount_unavailable",
        "destination_mismatch",
        "jellyfin_api_origin_invalid",
        "jellyfin_api_key_missing",
        "jellyfin_api_key_invalid",
        "jellyfin_auth_failed",
        "jellyfin_redirect_rejected",
        "jellyfin_timeout",
        "jellyfin_unreachable",
        "jellyfin_http_error",
        "timeline_not_configured",
        "timeline_invalid_host",
        "timeline_auth_failed",
        "timeline_not_found",
        "timeline_idempotency_conflict",
        "timeline_rejected",
        "timeline_redirect_rejected",
        "timeline_timeout",
        "timeline_unreachable",
        "timeline_http_error",
        "timeline_response_too_large",
        "timeline_invalid_response",
        "delivery_error",
    }
)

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
CandidateState = Literal[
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
]
CandidateLocation = Literal["incoming", "staging", "review", "movies"]
CandidateFileKind = Literal["video", "subtitle"]
CapturePhase = Literal["source", "captured"]
PlanPhase = Literal["planned", "capturing", "captured", "prepared", "published"]
ReviewReason = Literal[
    "title_missing",
    "year_missing",
    "no_match",
    "ambiguous_match",
    "metadata_unavailable",
    "name_collision",
    "space_reserve",
    "source_changed",
    "move_failed",
]
OutboxKind = Literal["jellyfin_refresh", "timeline_post"]
OutboxState = Literal["pending", "delivered"]
DeliverySummaryState = Literal["none", "pending", "delivered"]

_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_OWNED_STAGING_DIR_RE = re.compile(r"^[0-9a-f]{32}(?:\.review)?$")
_RESERVED_LAYOUT_NAMES: frozenset[str] = frozenset(
    {"incoming", ".staging", "review", "movies"}
)
_RESERVED_DEVICE_STEMS: frozenset[str] = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
MAX_FILENAME_BYTES = 255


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


def validate_outbox_error_code(value: str) -> str:
    if not isinstance(value, str) or value not in OUTBOX_ERROR_CODES:
        raise ValidationError(
            "invalid_outbox_error_code",
            "Outbox error code must be a recognized bounded code.",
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


def safe_display_name(relpath: str) -> str:
    """Return a bounded basename for UI display without directory prefixes or control chars."""
    base = posixpath.basename(relpath.replace("\\", "/"))
    cleaned = "".join(ch for ch in base if ord(ch) >= 32 and ord(ch) != 127).strip()
    if not cleaned:
        return "media-item"
    return cleaned[:MAX_DISPLAY_NAME_CHARS]


def parse_candidate_state_filter(raw_states: Sequence[str] | None) -> tuple[str, ...]:
    """Parse and validate comma-separated or repeated candidate state query parameters."""
    if raw_states is None:
        return ACTIONABLE_CANDIDATE_STATES
    if not raw_states or len(raw_states) > len(CANDIDATE_STATES) * 2:
        raise ValidationError(
            "invalid_state_filter",
            "State filter must contain recognized candidate states.",
        )
    seen: list[str] = []
    token_count = 0
    for raw in raw_states:
        if not isinstance(raw, str) or not raw.strip():
            raise ValidationError(
                "invalid_state_filter",
                "State filter must contain recognized candidate states.",
            )
        for part in raw.split(","):
            token_count += 1
            if token_count > len(CANDIDATE_STATES) * 2:
                raise ValidationError(
                    "invalid_state_filter",
                    "State filter has too many items.",
                )
            token = part.strip()
            if token not in CANDIDATE_STATES:
                raise ValidationError(
                    "invalid_state_filter",
                    "State filter must contain recognized candidate states.",
                )
            if token not in seen:
                seen.append(token)
    if not seen:
        raise ValidationError(
            "invalid_state_filter",
            "State filter must contain recognized candidate states.",
        )
    return tuple(seen)


def validate_list_bounds(limit: int, offset: int) -> tuple[int, int]:
    """Enforce bounded pagination parameters for candidate list queries."""
    if type(limit) is not int or not (1 <= limit <= MAX_CANDIDATE_LIST_LIMIT):
        raise ValidationError(
            "invalid_limit",
            f"Limit must be between 1 and {MAX_CANDIDATE_LIST_LIMIT}.",
        )
    if type(offset) is not int or not (0 <= offset <= MAX_CANDIDATE_LIST_OFFSET):
        raise ValidationError(
            "invalid_offset",
            f"Offset must be between 0 and {MAX_CANDIDATE_LIST_OFFSET}.",
        )
    return limit, offset


def summarize_delivery_state(
    deliveries: Sequence[DeliveryOutboxRecord],
) -> DeliverySummaryState:
    """Reduce a candidate's outbox rows to one privacy-safe summary state."""
    if not deliveries:
        return "none"
    if any(item.state == "pending" for item in deliveries):
        return "pending"
    return "delivered"


def proposed_target(detail: CandidateDetailRecord) -> str | None:
    """The library path of the video: the imported one, else the one the plan claims."""
    if detail.import_record is not None:
        return detail.import_record.target_relpath
    if detail.plan is not None:
        return detail.plan.target_relpath
    return None


def candidate_display_name(candidate: CandidateRecord) -> str:
    """Return a bounded primary basename suitable for UI lists and detail headers."""
    for item in candidate.files:
        if item.kind == "video":
            return safe_display_name(item.current_relpath)
    return safe_display_name(candidate.source_relpath)


def candidate_can_manual_import(
    candidate: CandidateRecord,
    plan: ImportPlanRecord | None,
) -> bool:
    """Return True iff the candidate currently satisfies manual review import preconditions."""
    if (
        candidate.state != "review"
        or candidate.location != "review"
        or plan is not None
    ):
        return False
    if not candidate.files:
        return False
    video_count = 0
    for item in candidate.files:
        parts = item.current_relpath.split("/")
        if (
            len(parts) != 3
            or parts[0] != "review"
            or parts[1] != candidate.id
            or item.sha256 is None
            or item.capture_phase != "captured"
        ):
            return False
        if item.kind == "video":
            video_count += 1
    return video_count == 1


def cast_candidate_state(value: str) -> CandidateState:
    return cast(CandidateState, value)


def is_owned_staging_dir_name(name: str) -> bool:
    """Return True iff `name` is strictly an importer-owned `.staging/` directory name."""
    return isinstance(name, str) and _OWNED_STAGING_DIR_RE.fullmatch(name) is not None


def _has_unsafe_unicode_char(text: str) -> bool:
    return any(
        ord(ch) < 32
        or ord(ch) == 127
        or 0xD800 <= ord(ch) <= 0xDFFF
        or unicodedata.category(ch) in ("Cc", "Cf", "Cs")
        for ch in text
    )


def is_safe_library_component(name: str) -> bool:
    """Return True iff `name` is a safe, non-reserved single component for `Movies/`."""
    try:
        validated = validate_basename(name)
    except ValidationError:
        return False
    if validated is None or validated.startswith("."):
        return False
    if validated.endswith((" ", ".")):
        return False
    if _has_unsafe_unicode_char(validated):
        return False
    if len(validated.encode("utf-8")) > MAX_FILENAME_BYTES:
        return False
    folded = validated.casefold()
    if folded in _RESERVED_LAYOUT_NAMES:
        return False
    stem = folded.split(".", 1)[0]
    return stem not in _RESERVED_DEVICE_STEMS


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
class ImportPlanRecord:
    """Durable C2 import plan committed by C1 or manual queue."""

    candidate_id: str
    staging_relpath: str
    target_relpath: str
    normalized_title: str
    year: int
    provider_kind: str | None
    provider_id: str | None
    phase: str
    created_at: str

    @property
    def target_dir_relpath(self) -> str:
        return posixpath.dirname(self.target_relpath)


@dataclass(frozen=True, slots=True)
class ReviewPlacementPlan:
    """Complete immutable C1 review-placement plan awaiting C2 filesystem placement."""

    candidate_id: str
    review_reason: str
    staging_relpath: str
    review_relpath: str
    members: tuple[CandidateFileRecord, ...]


@dataclass(frozen=True, slots=True)
class ImportRecord:
    """Completed movie import committed atomically with its delivery outbox rows."""

    id: str
    candidate_id: str
    target_relpath: str
    title: str
    year: int
    imported_at: str


@dataclass(frozen=True, slots=True)
class DeliveryOutboxRecord:
    """Durable side-effect delivery outbox row created atomically with an import."""

    import_id: str
    kind: str
    state: str
    attempts: int
    next_attempt_at: str
    last_error_code: str | None
    delivered_at: str | None


@dataclass(frozen=True, slots=True)
class PendingOutboxItem:
    """One pending delivery outbox joined with its committed import and candidate files."""

    outbox: DeliveryOutboxRecord
    import_record: ImportRecord
    candidate: CandidateRecord


def import_staging_relpath(candidate_id: str) -> str:
    clean = validate_hex32_id(candidate_id)
    return f".staging/{clean}"


def review_staging_relpath(candidate_id: str) -> str:
    clean = validate_hex32_id(candidate_id)
    return f".staging/{clean}.review"


def review_target_relpath(candidate_id: str) -> str:
    clean = validate_hex32_id(candidate_id)
    return f"review/{clean}"


def extract_review_placement_plan(candidate: CandidateRecord) -> ReviewPlacementPlan:
    """Validate and construct the derived C2 review-placement plan from a candidate."""
    if candidate.state != "staging" or candidate.location != "incoming":
        raise ValidationError(
            "invalid_review_plan",
            "Review placement plan requires state=staging and location=incoming.",
        )
    if candidate.review_reason not in REVIEW_REASONS:
        raise ValidationError(
            "invalid_review_plan",
            "Review placement plan requires a valid review_reason.",
        )
    if not candidate.files:
        raise ValidationError(
            "invalid_review_plan",
            "Review placement plan requires at least one planned member.",
        )
    seen_dest: set[str] = set()
    for member in candidate.files:
        if (
            member.source_relpath is None
            or member.dest_basename is None
            or member.sha256 is None
            or member.capture_phase != "source"
        ):
            raise ValidationError(
                "invalid_review_plan",
                "Every review plan member must fix source_relpath, dest_basename, sha256, and source phase.",
            )
        dest_key = member.dest_basename.casefold()
        if dest_key in seen_dest:
            raise ValidationError(
                "invalid_review_plan",
                "Review plan members must have distinct destination basenames.",
            )
        seen_dest.add(dest_key)
    return ReviewPlacementPlan(
        candidate_id=candidate.id,
        review_reason=candidate.review_reason,
        staging_relpath=review_staging_relpath(candidate.id),
        review_relpath=review_target_relpath(candidate.id),
        members=candidate.files,
    )


@dataclass(frozen=True, slots=True)
class StorageStatusSummary:
    candidate_counts: dict[str, int]
    pending_deliveries: int
    oldest_pending_delivery_at: str | None


@dataclass(frozen=True, slots=True)
class CandidateDetailRecord:
    """Candidate joined with its optional import plan, import record, and delivery outboxes."""

    candidate: CandidateRecord
    plan: ImportPlanRecord | None
    import_record: ImportRecord | None
    deliveries: tuple[DeliveryOutboxRecord, ...]


@dataclass(frozen=True, slots=True)
class CandidateListPage:
    """Bounded page of candidates ordered newest actionable first."""

    items: tuple[CandidateDetailRecord, ...]
    total: int
    limit: int
    offset: int
    states: tuple[str, ...]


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


class ManualImportRequest(BaseModel):
    """Bounded CAS payload for queueing a placed review candidate for import."""

    model_config = ConfigDict(extra="forbid")

    expected_version: StrictInt
    title: StrictStr
    year: StrictInt


class ManualImportResponse(BaseModel):
    """HTTP 202 response confirming a review candidate was queued (never moved)."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["queued"] = "queued"
    id: str
    state: Literal["queued"]
    location: Literal["review"]
    version: int
    parsed_title: str | None
    parsed_year: int | None
    proposed_title: str
    proposed_year: int
    review_reason: str | None
    target_relpath: str
    plan_phase: Literal["planned"]
    updated_at: str


class CandidateFileSummaryResponse(BaseModel):
    """Privacy-safe bounded file metadata (basename and size only; no inodes or raw paths)."""

    model_config = ConfigDict(extra="forbid")

    kind: CandidateFileKind
    name: str
    size: int
    capture_phase: CapturePhase


class CandidatePlanSummaryResponse(BaseModel):
    """Proposed/queued import target without internal staging paths or provider IDs."""

    model_config = ConfigDict(extra="forbid")

    normalized_title: str
    year: int
    target_relpath: str
    phase: PlanPhase
    created_at: str


class CandidateImportSummaryResponse(BaseModel):
    """Completed import summary for a candidate."""

    model_config = ConfigDict(extra="forbid")

    id: str
    title: str
    year: int
    target_relpath: str
    imported_at: str


class DeliveryOutboxSummaryResponse(BaseModel):
    """Privacy-safe delivery outbox state with bounded error code only."""

    model_config = ConfigDict(extra="forbid")

    kind: OutboxKind
    state: OutboxState
    attempts: int
    next_attempt_at: str
    last_error_code: str | None
    delivered_at: str | None


class CandidateSummaryResponse(BaseModel):
    """Bounded summary row for GET /media/api/candidates."""

    model_config = ConfigDict(extra="forbid")

    id: str
    display_name: str
    state: CandidateState
    location: CandidateLocation
    version: int
    parsed_title: str | None
    parsed_year: int | None
    proposed_title: str | None
    proposed_year: int | None
    review_reason: ReviewReason | None
    proposed_target: str | None
    can_manual_import: bool
    file_count: int
    subtitle_count: int
    total_bytes: int
    delivery_state: DeliverySummaryState
    first_seen_at: str
    updated_at: str


class CandidateListResponse(BaseModel):
    """Bounded page of candidates ordered newest actionable first."""

    model_config = ConfigDict(extra="forbid")

    items: list[CandidateSummaryResponse]
    total: int
    limit: int
    offset: int
    has_more: bool
    states: list[CandidateState]


class CandidateDetailResponse(BaseModel):
    """Bounded detail view for GET /media/api/candidates/{id}."""

    model_config = ConfigDict(extra="forbid")

    id: str
    display_name: str
    state: CandidateState
    location: CandidateLocation
    version: int
    parsed_title: str | None
    parsed_year: int | None
    proposed_title: str | None
    proposed_year: int | None
    review_reason: ReviewReason | None
    proposed_target: str | None
    can_manual_import: bool
    file_count: int
    files_truncated: bool
    total_bytes: int
    files: list[CandidateFileSummaryResponse]
    plan: CandidatePlanSummaryResponse | None
    import_record: CandidateImportSummaryResponse | None
    deliveries: list[DeliveryOutboxSummaryResponse]
    delivery_state: DeliverySummaryState
    first_seen_at: str
    stable_since: str | None
    updated_at: str
