"""Strict public domain models, validation, and policy helpers (NM-268 R1).

Provides the explicit public metadata, correction, filter, pagination, text
range, and lifecycle receipt contracts shared by future HTTP/agent layers.
Prevents raw `update_content` from leaking as a public interface, redacts all
private plaintext in `repr`/`str`, and enforces strict allowlists and bounds.
"""

from __future__ import annotations

import base64
import copy
import json
import math
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from .errors import DomainValidationError, VaultCorruptionError
from .rules import (
    ALLOWED_CATEGORIES,
    ALLOWED_REASONS,
    EXPIRY_CATEGORIES,
    MAX_DATE_YEAR,
    MAX_TAX_YEAR,
    MIN_DATE_YEAR,
    MIN_TAX_YEAR,
    Category,
)
from .search import MAX_SEARCH_CANDIDATES, SearchSnippet, parse_search_query

DocumentState = Literal["processing", "ready", "needs_review", "failed"]
ReviewState = Literal["none", "pending", "reviewed"]
ExpiryWindow = Literal[
    "expired",
    "within_7d",
    "within_30d",
    "within_90d",
    "within_180d",
    "has_expiry",
]

CONFIRMABLE_FIELDS: tuple[str, ...] = (
    "category",
    "issue_date",
    "expiry_date",
    "tax_year",
)
CONFIRMABLE_FIELD_SET: frozenset[str] = frozenset(CONFIRMABLE_FIELDS)
ALLOWED_CORRECTION_FIELDS: frozenset[str] = frozenset(
    {
        "display_name",
        "category",
        "tags",
        "issue_date",
        "expiry_date",
        "tax_year",
        "confirmations",
        "reminders_enabled",
    }
)
ALLOWED_QUERY_FIELDS: frozenset[str] = frozenset(
    {
        "q",
        "category",
        "state",
        "review_state",
        "needs_review",
        "expiry_from",
        "expiry_to",
        "expiry_window",
        "tax_year",
        "tag",
        "reminders_enabled",
        "trash",
        "limit",
        "cursor",
    }
)
EXPIRY_WINDOWS: frozenset[str] = frozenset(
    {
        "expired",
        "within_7d",
        "within_30d",
        "within_90d",
        "within_180d",
        "has_expiry",
    }
)
_WINDOW_DAYS: dict[str, int] = {
    "within_7d": 7,
    "within_30d": 30,
    "within_90d": 90,
    "within_180d": 180,
}

_VALID_DOC_STATES: frozenset[str] = frozenset(
    {"processing", "ready", "needs_review", "failed"}
)
_VALID_REVIEW_STATES: frozenset[str] = frozenset({"none", "pending", "reviewed"})

MAX_DISPLAY_NAME_CHARS = 200
MAX_TAGS = 20
MAX_TAG_CHARS = 64
DEFAULT_LIST_LIMIT = 50
MAX_LIST_LIMIT = 100
DEFAULT_TEXT_LIMIT = 20_000
MAX_TEXT_LIMIT = 200_000
MAX_TEXT_OFFSET = 2_000_000
MAX_PAGE_NUMBER = 100
MAX_CURSOR_CHARS = 256
TRASH_RETENTION_DAYS = 30
MAX_RETENTION_DAYS = 3650
MAX_PURGE_BATCH = 500
BACKUP_AGING_NOTICE = (
    "Deleted from the live vault. Prior encrypted backup snapshots age out under "
    "the platform backup retention policy rather than being erased immediately."
)

_ISO_DATE_RE = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})$")
_DOC_ID_RE = re.compile(r"^doc_[0-9a-f]{32}$")
_UTC_TS_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z$"
)
_MACHINE_METADATA_KEYS: tuple[str, ...] = (
    "rules_version",
    "confidence",
    "category_confidence",
    "ocr_confidence",
    "needs_review",
    "reasons",
    "candidates",
    "proposals",
    "ocr",
)
_OPERATOR_PRESERVED_KEYS: tuple[str, ...] = (
    "display_name",
    "tags",
    "reminders_enabled",
    "original_filename",
)
_REVIEW_CORRECTION_FIELDS: frozenset[str] = frozenset(
    {"category", "issue_date", "expiry_date", "tax_year", "confirmations"}
)


class _UnsetType:
    """Sentinel distinguishing omitted fields from explicit `None`."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "UNSET"


UNSET = _UnsetType()


def purge_confirmation_token(doc_id: str) -> str:
    """Return the exact permanent-purge confirmation token for one opaque document id."""
    if type(doc_id) is not str or _DOC_ID_RE.fullmatch(doc_id) is None:
        raise DomainValidationError("invalid_purge_confirmation")
    return f"purge:{doc_id}"


def _require_strict_utf8(value: str, error_code: str) -> None:
    bad = False
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        bad = True
    if bad:
        raise DomainValidationError(error_code)


def _has_forbidden_text_char(value: str) -> bool:
    return any(
        ord(ch) < 32 or ord(ch) == 127 or unicodedata.category(ch) in {"Cc", "Cf"}
        for ch in value
    )


def _validate_clean_string(
    value: Any,
    *,
    max_chars: int,
    error_code: str,
) -> str:
    if type(value) is not str:
        raise DomainValidationError(error_code)
    _require_strict_utf8(value, error_code)
    if _has_forbidden_text_char(value):
        raise DomainValidationError(error_code)
    stripped = value.strip()
    if not stripped or len(stripped) > max_chars:
        raise DomainValidationError(error_code)
    return stripped


def _validate_iso_date(value: Any, *, error_code: str = "invalid_date") -> str:
    if type(value) is not str:
        raise DomainValidationError(error_code)
    match = _ISO_DATE_RE.fullmatch(value)
    if match is None:
        raise DomainValidationError(error_code)
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    if not (MIN_DATE_YEAR <= year <= MAX_DATE_YEAR):
        raise DomainValidationError(error_code)
    invalid = False
    try:
        date(year, month, day)
    except ValueError:
        invalid = True
    if invalid:
        raise DomainValidationError(error_code)
    return value


def _validate_category(value: Any, *, error_code: str = "invalid_category") -> Category:
    if type(value) is not str or value not in ALLOWED_CATEGORIES:
        raise DomainValidationError(error_code)
    return value  # type: ignore[return-value]


def _validate_tax_year(value: Any, *, error_code: str = "invalid_tax_year") -> int:
    if type(value) is not int or not (MIN_TAX_YEAR <= value <= MAX_TAX_YEAR):
        raise DomainValidationError(error_code)
    return value


def _validate_tags(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or len(value) > MAX_TAGS:
        raise DomainValidationError("invalid_tags")
    deduped: list[str] = []
    seen: set[str] = set()
    for raw_tag in value:
        tag = _validate_clean_string(
            raw_tag, max_chars=MAX_TAG_CHARS, error_code="invalid_tags"
        )
        folded = tag.casefold()
        if folded not in seen:
            seen.add(folded)
            deduped.append(tag)
    return tuple(deduped)


def _validate_confirmations_patch(value: Any) -> dict[str, bool]:
    if type(value) is not dict or not value:
        raise DomainValidationError("invalid_confirmations")
    cleaned: dict[str, bool] = {}
    for key, flag in value.items():
        if type(key) is not str or key not in CONFIRMABLE_FIELD_SET:
            raise DomainValidationError("invalid_confirmations")
        if type(flag) is not bool:
            raise DomainValidationError("invalid_confirmations")
        cleaned[key] = flag
    return cleaned


def parse_utc_timestamp(value: str) -> datetime:
    """Parse a stored UTC ISO-8601 timestamp strictly; fail closed on corruption."""
    if type(value) is not str or _UTC_TS_RE.fullmatch(value) is None:
        raise VaultCorruptionError()
    failed = False
    parsed: datetime | None = None
    try:
        parsed = datetime.fromisoformat(value[:-1]).replace(tzinfo=UTC)
    except ValueError:
        failed = True
    if failed or parsed is None:
        raise VaultCorruptionError()
    return parsed


@dataclass(frozen=True, slots=True)
class ConfirmationFlags:
    """Per-field explicit/auto confirmation state (redacted repr)."""

    category: bool = False
    issue_date: bool = False
    expiry_date: bool = False
    tax_year: bool = False

    def to_dict(self) -> dict[str, bool]:
        return {
            "category": self.category,
            "issue_date": self.issue_date,
            "expiry_date": self.expiry_date,
            "tax_year": self.tax_year,
        }

    def __repr__(self) -> str:
        return "ConfirmationFlags(redacted)"

    __str__ = __repr__


@dataclass(frozen=True, slots=True)
class CategoryScore:
    """Candidate deterministic category score (redacted repr)."""

    category: Category
    score: int

    def to_dict(self) -> dict[str, Any]:
        return {"category": self.category, "score": self.score}

    def __repr__(self) -> str:
        return "CategoryScore(redacted)"

    __str__ = __repr__


@dataclass(frozen=True, slots=True)
class OCRPageSummary:
    """Content-free OCR page quality summary stored inside encrypted metadata."""

    page_number: int
    source: str
    confidence: float | None
    char_count: int
    elapsed_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "page_number": self.page_number,
            "source": self.source,
            "confidence": self.confidence,
            "char_count": self.char_count,
            "elapsed_ms": self.elapsed_ms,
        }


@dataclass(frozen=True, slots=True)
class OCRSummary:
    """Content-free OCR telemetry summary stored inside encrypted metadata."""

    backend: str
    mime: str
    page_count: int
    truncated: bool
    elapsed_ms: float
    peak_rss_mb: float
    pages: tuple[OCRPageSummary, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "mime": self.mime,
            "page_count": self.page_count,
            "truncated": self.truncated,
            "elapsed_ms": self.elapsed_ms,
            "peak_rss_mb": self.peak_rss_mb,
            "pages": [page.to_dict() for page in self.pages],
        }


def _parse_stored_optional_float(
    raw: Mapping[str, Any],
    key: str,
    *,
    lo: float = 0.0,
    hi: float = 1.0,
) -> float | None:
    if key not in raw or raw[key] is None:
        return None
    val = raw[key]
    if type(val) not in (int, float):
        raise VaultCorruptionError()
    fval = float(val)
    if not math.isfinite(fval) or not (lo <= fval <= hi):
        raise VaultCorruptionError()
    return fval


def _parse_stored_confirmations(raw: Mapping[str, Any]) -> ConfirmationFlags:
    conf = raw.get("confirmations")
    if conf is None:
        return ConfirmationFlags()
    if type(conf) is not dict:
        raise VaultCorruptionError()
    parsed: dict[str, bool] = {}
    for field in CONFIRMABLE_FIELDS:
        flag = conf.get(field, False)
        if type(flag) is not bool:
            raise VaultCorruptionError()
        parsed[field] = flag
    return ConfirmationFlags(**parsed)


def _parse_stored_reasons(raw: Mapping[str, Any]) -> tuple[str, ...]:
    reasons = raw.get("reasons")
    if reasons is None:
        return ()
    if type(reasons) is not list:
        raise VaultCorruptionError()
    out: list[str] = []
    for item in reasons:
        if type(item) is not str or item not in ALLOWED_REASONS:
            raise VaultCorruptionError()
        out.append(item)
    return tuple(out)


def _parse_stored_candidates(raw: Mapping[str, Any]) -> tuple[CategoryScore, ...]:
    candidates = raw.get("candidates")
    if candidates is None:
        return ()
    if type(candidates) is not list:
        raise VaultCorruptionError()
    out: list[CategoryScore] = []
    for item in candidates:
        if type(item) is not dict:
            raise VaultCorruptionError()
        cat = item.get("category")
        score = item.get("score")
        if type(cat) is not str or cat not in ALLOWED_CATEGORIES:
            raise VaultCorruptionError()
        if type(score) is not int or score < 0:
            raise VaultCorruptionError()
        out.append(CategoryScore(category=cat, score=score))  # type: ignore[arg-type]
    return tuple(out)


def _parse_stored_ocr_page(page: Any) -> OCRPageSummary:
    if type(page) is not dict:
        raise VaultCorruptionError()
    page_num = page.get("page_number")
    source = page.get("source")
    conf = _parse_stored_optional_float(page, "confidence")
    char_count = page.get("char_count")
    elapsed = _parse_stored_optional_float(page, "elapsed_ms", lo=0.0, hi=1e9)
    if (
        type(page_num) is not int
        or page_num < 1
        or type(source) is not str
        or not source
        or type(char_count) is not int
        or char_count < 0
        or elapsed is None
    ):
        raise VaultCorruptionError()
    return OCRPageSummary(
        page_number=page_num,
        source=source,
        confidence=conf,
        char_count=char_count,
        elapsed_ms=elapsed,
    )


def _require_non_empty_str(raw: Mapping[str, Any], key: str) -> str:
    val = raw.get(key)
    if type(val) is not str or not val:
        raise VaultCorruptionError()
    return val


def _parse_stored_ocr_fields(
    ocr: Mapping[str, Any],
) -> tuple[str, str, int, bool, float, float, list[Any]]:
    backend = _require_non_empty_str(ocr, "backend")
    mime = _require_non_empty_str(ocr, "mime")
    page_count = ocr.get("page_count")
    truncated = ocr.get("truncated")
    elapsed = _parse_stored_optional_float(ocr, "elapsed_ms", lo=0.0, hi=1e9)
    rss = _parse_stored_optional_float(ocr, "peak_rss_mb", lo=0.0, hi=1e9)
    raw_pages = ocr.get("pages")
    if (
        type(page_count) is not int
        or page_count < 0
        or type(truncated) is not bool
        or elapsed is None
        or rss is None
        or type(raw_pages) is not list
    ):
        raise VaultCorruptionError()
    return backend, mime, page_count, truncated, elapsed, rss, raw_pages


def _parse_stored_ocr(raw: Mapping[str, Any]) -> OCRSummary | None:
    ocr = raw.get("ocr")
    if ocr is None:
        return None
    if type(ocr) is not dict:
        raise VaultCorruptionError()
    backend, mime, page_count, truncated, elapsed, rss, raw_pages = (
        _parse_stored_ocr_fields(ocr)
    )
    pages = tuple(_parse_stored_ocr_page(item) for item in raw_pages)
    return OCRSummary(
        backend=backend,
        mime=mime,
        page_count=page_count,
        truncated=truncated,
        elapsed_ms=elapsed,
        peak_rss_mb=rss,
        pages=pages,
    )


def _parse_stored_date(raw: Mapping[str, Any], key: str) -> str | None:
    val = raw.get(key)
    if val is None:
        return None
    try:
        return _validate_iso_date(val)
    except DomainValidationError:
        pass
    raise VaultCorruptionError()


def _parse_stored_tags(raw: Mapping[str, Any]) -> tuple[str, ...]:
    val = raw.get("tags")
    if val is None:
        return ()
    if type(val) is not list or any(type(item) is not str for item in val):
        raise VaultCorruptionError()
    return tuple(val)


def _parse_stored_optional_str(raw: Mapping[str, Any], key: str) -> str | None:
    val = raw.get(key)
    if val is not None and type(val) is not str:
        raise VaultCorruptionError()
    return val


def _parse_stored_category(raw: Mapping[str, Any]) -> Category | None:
    val = raw.get("category")
    if val is None:
        return None
    if type(val) is not str or val not in ALLOWED_CATEGORIES:
        raise VaultCorruptionError()
    return val  # type: ignore[return-value]


def _parse_stored_tax_year(raw: Mapping[str, Any]) -> int | None:
    val = raw.get("tax_year")
    if val is None:
        return None
    if type(val) is not int or not (MIN_TAX_YEAR <= val <= MAX_TAX_YEAR):
        raise VaultCorruptionError()
    return val


def _parse_stored_bool(raw: Mapping[str, Any], key: str, *, default: bool) -> bool:
    val = raw.get(key, default)
    if type(val) is not bool:
        raise VaultCorruptionError()
    return val


@dataclass(frozen=True, slots=True)
class DocumentMetadata:
    """Strict public decrypted document metadata (omits `original_filename`; redacted repr)."""

    display_name: str | None
    category: Category | None
    tags: tuple[str, ...]
    issue_date: str | None
    expiry_date: str | None
    tax_year: int | None
    confirmations: ConfirmationFlags
    reminders_enabled: bool
    confidence: float | None
    category_confidence: float | None
    ocr_confidence: float | None
    needs_review: bool
    reasons: tuple[str, ...]
    candidates: tuple[CategoryScore, ...]
    rules_version: str | None
    ocr: OCRSummary | None

    @classmethod
    def from_stored(cls, raw: Mapping[str, Any]) -> DocumentMetadata:
        if not isinstance(raw, Mapping):
            raise VaultCorruptionError()
        return cls(
            display_name=_parse_stored_optional_str(raw, "display_name"),
            category=_parse_stored_category(raw),
            tags=_parse_stored_tags(raw),
            issue_date=_parse_stored_date(raw, "issue_date"),
            expiry_date=_parse_stored_date(raw, "expiry_date"),
            tax_year=_parse_stored_tax_year(raw),
            confirmations=_parse_stored_confirmations(raw),
            reminders_enabled=_parse_stored_bool(
                raw, "reminders_enabled", default=True
            ),
            confidence=_parse_stored_optional_float(raw, "confidence"),
            category_confidence=_parse_stored_optional_float(
                raw, "category_confidence"
            ),
            ocr_confidence=_parse_stored_optional_float(raw, "ocr_confidence"),
            needs_review=_parse_stored_bool(raw, "needs_review", default=False),
            reasons=_parse_stored_reasons(raw),
            candidates=_parse_stored_candidates(raw),
            rules_version=_parse_stored_optional_str(raw, "rules_version"),
            ocr=_parse_stored_ocr(raw),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "display_name": self.display_name,
            "category": self.category,
            "tags": list(self.tags),
            "issue_date": self.issue_date,
            "expiry_date": self.expiry_date,
            "tax_year": self.tax_year,
            "confirmations": self.confirmations.to_dict(),
            "reminders_enabled": self.reminders_enabled,
            "confidence": self.confidence,
            "category_confidence": self.category_confidence,
            "ocr_confidence": self.ocr_confidence,
            "needs_review": self.needs_review,
            "reasons": list(self.reasons),
            "candidates": [c.to_dict() for c in self.candidates],
            "rules_version": self.rules_version,
            "ocr": self.ocr.to_dict() if self.ocr is not None else None,
        }

    def __repr__(self) -> str:
        return "DocumentMetadata(redacted)"

    __str__ = __repr__


@dataclass(frozen=True, slots=True)
class DocumentListItem:
    """Public list/search row (redacts all decrypted fields in repr/str)."""

    id: str
    state: DocumentState
    review_state: ReviewState
    version: int
    source_kind: str
    mime: str
    ciphertext_size: int
    created_at: str
    updated_at: str
    deleted_at: str | None
    last_error_code: str | None
    has_text: bool
    display_name: str | None
    category: Category | None
    tags: tuple[str, ...]
    issue_date: str | None
    expiry_date: str | None
    tax_year: int | None
    confirmations: ConfirmationFlags
    reminders_enabled: bool
    needs_review: bool
    confidence: float | None
    page_count: int | None
    snippet: SearchSnippet | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "state": self.state,
            "review_state": self.review_state,
            "version": self.version,
            "source_kind": self.source_kind,
            "mime": self.mime,
            "ciphertext_size": self.ciphertext_size,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "deleted_at": self.deleted_at,
            "last_error_code": self.last_error_code,
            "has_text": self.has_text,
            "display_name": self.display_name,
            "category": self.category,
            "tags": list(self.tags),
            "issue_date": self.issue_date,
            "expiry_date": self.expiry_date,
            "tax_year": self.tax_year,
            "confirmations": self.confirmations.to_dict(),
            "reminders_enabled": self.reminders_enabled,
            "needs_review": self.needs_review,
            "confidence": self.confidence,
            "page_count": self.page_count,
            "snippet": self.snippet.to_dict() if self.snippet is not None else None,
        }

    def __repr__(self) -> str:
        return (
            f"DocumentListItem(id={self.id!r}, state={self.state!r}, "
            f"review_state={self.review_state!r}, version={self.version}, "
            f"trashed={self.deleted_at is not None}, "
            f"has_snippet={self.snippet is not None})"
        )

    __str__ = __repr__


@dataclass(frozen=True, slots=True)
class DocumentListPage:
    """Paginated list/search response (redacted repr)."""

    items: tuple[DocumentListItem, ...]
    limit: int
    has_more: bool
    next_cursor: str | None
    candidates_truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "items": [item.to_dict() for item in self.items],
            "limit": self.limit,
            "has_more": self.has_more,
            "next_cursor": self.next_cursor,
            "candidates_truncated": self.candidates_truncated,
        }

    def __repr__(self) -> str:
        return (
            f"DocumentListPage(count={len(self.items)}, limit={self.limit}, "
            f"has_more={self.has_more}, candidates_truncated={self.candidates_truncated})"
        )

    __str__ = __repr__


@dataclass(frozen=True, slots=True)
class DocumentDetail:
    """Public single-document detail response (no OCR body or original bytes; redacted repr)."""

    id: str
    state: DocumentState
    review_state: ReviewState
    version: int
    source_kind: str
    mime: str
    ciphertext_size: int
    created_at: str
    updated_at: str
    deleted_at: str | None
    last_error_code: str | None
    has_text: bool
    job_state: str | None
    job_attempts: int | None
    metadata: DocumentMetadata

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "state": self.state,
            "review_state": self.review_state,
            "version": self.version,
            "source_kind": self.source_kind,
            "mime": self.mime,
            "ciphertext_size": self.ciphertext_size,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "deleted_at": self.deleted_at,
            "last_error_code": self.last_error_code,
            "has_text": self.has_text,
            "job_state": self.job_state,
            "job_attempts": self.job_attempts,
            "metadata": self.metadata.to_dict(),
        }

    def __repr__(self) -> str:
        return (
            f"DocumentDetail(id={self.id!r}, state={self.state!r}, "
            f"review_state={self.review_state!r}, version={self.version}, "
            f"trashed={self.deleted_at is not None}, has_text={self.has_text})"
        )

    __str__ = __repr__


@dataclass(frozen=True, slots=True)
class DocumentTextRange:
    """Bounded OCR text range response (redacts `text` in repr/str)."""

    document_id: str
    version: int
    page: int | None
    page_count: int
    offset: int
    limit: int
    total_chars: int
    returned_chars: int
    has_more: bool
    next_offset: int | None
    truncated: bool
    text: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "version": self.version,
            "page": self.page,
            "page_count": self.page_count,
            "offset": self.offset,
            "limit": self.limit,
            "total_chars": self.total_chars,
            "returned_chars": self.returned_chars,
            "has_more": self.has_more,
            "next_offset": self.next_offset,
            "truncated": self.truncated,
            "text": self.text,
        }

    def __repr__(self) -> str:
        return (
            f"DocumentTextRange(document_id={self.document_id!r}, "
            f"version={self.version}, page={self.page!r}, "
            f"page_count={self.page_count}, offset={self.offset}, "
            f"returned_chars={self.returned_chars}, total_chars={self.total_chars}, "
            f"has_more={self.has_more})"
        )

    __str__ = __repr__


@dataclass(frozen=True, slots=True)
class PurgeReceipt:
    """Permanent-purge operational receipt with explicit backup-aging notice."""

    document_id: str
    purged_version: int
    purged_at: str
    backup_notice: str = BACKUP_AGING_NOTICE

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "purged_version": self.purged_version,
            "purged_at": self.purged_at,
            "backup_notice": self.backup_notice,
        }


@dataclass(frozen=True, slots=True)
class ExpiredTrashPurgeResult:
    """Operational summary of one 30-day trash retention purge pass."""

    purged_ids: tuple[str, ...]
    purged_count: int
    cutoff_at: str
    has_more: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "purged_ids": list(self.purged_ids),
            "purged_count": self.purged_count,
            "cutoff_at": self.cutoff_at,
            "has_more": self.has_more,
        }


def _validate_optional_display_name(value: Any) -> str | None:
    if value is None:
        return None
    return _validate_clean_string(
        value, max_chars=MAX_DISPLAY_NAME_CHARS, error_code="invalid_display_name"
    )


def _validate_optional_date(value: Any) -> str | None:
    return None if value is None else _validate_iso_date(value)


def _validate_optional_tax_year(value: Any) -> int | None:
    return None if value is None else _validate_tax_year(value)


def _validate_reminders_enabled(value: Any) -> bool:
    if type(value) is not bool:
        raise DomainValidationError("invalid_reminders_enabled")
    return value


@dataclass(frozen=True, slots=True)
class DocumentCorrection:
    """Validated public correction patch over the strict 8-field allowlist."""

    display_name: str | None | _UnsetType = UNSET
    category: Category | _UnsetType = UNSET
    tags: tuple[str, ...] | _UnsetType = UNSET
    issue_date: str | None | _UnsetType = UNSET
    expiry_date: str | None | _UnsetType = UNSET
    tax_year: int | None | _UnsetType = UNSET
    confirmations: Mapping[str, bool] | _UnsetType = UNSET
    reminders_enabled: bool | _UnsetType = UNSET

    def __post_init__(self) -> None:
        supplied = self.supplied_fields()
        if not supplied:
            raise DomainValidationError("empty_correction")
        if not isinstance(self.display_name, _UnsetType):
            object.__setattr__(
                self,
                "display_name",
                _validate_optional_display_name(self.display_name),
            )
        if not isinstance(self.category, _UnsetType):
            object.__setattr__(self, "category", _validate_category(self.category))
        if not isinstance(self.tags, _UnsetType):
            object.__setattr__(self, "tags", _validate_tags(self.tags))
        if not isinstance(self.issue_date, _UnsetType):
            object.__setattr__(
                self, "issue_date", _validate_optional_date(self.issue_date)
            )
        if not isinstance(self.expiry_date, _UnsetType):
            object.__setattr__(
                self, "expiry_date", _validate_optional_date(self.expiry_date)
            )
        if not isinstance(self.tax_year, _UnsetType):
            object.__setattr__(
                self, "tax_year", _validate_optional_tax_year(self.tax_year)
            )
        if not isinstance(self.confirmations, _UnsetType):
            object.__setattr__(
                self,
                "confirmations",
                _validate_confirmations_patch(self.confirmations),
            )
        if not isinstance(self.reminders_enabled, _UnsetType):
            object.__setattr__(
                self,
                "reminders_enabled",
                _validate_reminders_enabled(self.reminders_enabled),
            )

    def supplied_fields(self) -> frozenset[str]:
        return frozenset(
            name
            for name in ALLOWED_CORRECTION_FIELDS
            if not isinstance(getattr(self, name), _UnsetType)
        )

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> DocumentCorrection:
        if not isinstance(payload, Mapping):
            raise DomainValidationError("unknown_field")
        if not payload:
            raise DomainValidationError("empty_correction")
        unknown = [
            key
            for key in payload
            if type(key) is not str or key not in ALLOWED_CORRECTION_FIELDS
        ]
        if unknown:
            raise DomainValidationError("unknown_field")
        return cls(**dict(payload))

    def __repr__(self) -> str:
        fields = ",".join(sorted(self.supplied_fields()))
        return f"DocumentCorrection(fields=[{fields}])"

    __str__ = __repr__


def coerce_correction(
    correction: DocumentCorrection | Mapping[str, Any],
) -> DocumentCorrection:
    if isinstance(correction, DocumentCorrection):
        return correction
    if isinstance(correction, Mapping):
        return DocumentCorrection.from_mapping(correction)
    raise DomainValidationError("unknown_field")


def _validate_query_pagination(limit: Any, cursor: Any) -> tuple[int, str | None]:
    if type(limit) is not int or not (1 <= limit <= MAX_LIST_LIMIT):
        raise DomainValidationError("invalid_pagination")
    if cursor is None:
        return limit, None
    if (
        type(cursor) is not str
        or not cursor
        or len(cursor) > MAX_CURSOR_CHARS
        or not cursor.isascii()
    ):
        raise DomainValidationError("invalid_pagination")
    return limit, cursor


def _validate_optional_enum(value: Any, allowed: frozenset[str]) -> str | None:
    if value is None:
        return None
    if type(value) is not str or value not in allowed:
        raise DomainValidationError("invalid_filter")
    return value


def _validate_state_filters(
    *,
    state: Any,
    review_state: Any,
    needs_review: Any,
) -> dict[str, Any]:
    validated_state = _validate_optional_enum(state, _VALID_DOC_STATES)
    validated_review = _validate_optional_enum(review_state, _VALID_REVIEW_STATES)
    if needs_review is not None and type(needs_review) is not bool:
        raise DomainValidationError("invalid_filter")
    if (
        validated_review is not None
        and needs_review is not None
        and (validated_review == "pending") != needs_review
    ):
        raise DomainValidationError("invalid_filter")
    return {
        "state": validated_state,
        "review_state": validated_review,
        "needs_review": needs_review,
    }


def _validate_expiry_query_filters(
    *,
    expiry_from: Any,
    expiry_to: Any,
    expiry_window: Any,
) -> dict[str, Any]:
    ef = (
        None
        if expiry_from is None
        else _validate_iso_date(expiry_from, error_code="invalid_filter")
    )
    et = (
        None
        if expiry_to is None
        else _validate_iso_date(expiry_to, error_code="invalid_filter")
    )
    if ef is not None and et is not None and ef > et:
        raise DomainValidationError("invalid_filter")
    window = _validate_optional_enum(expiry_window, EXPIRY_WINDOWS)
    if window is not None and (ef is not None or et is not None):
        raise DomainValidationError("invalid_filter")
    return {"expiry_from": ef, "expiry_to": et, "expiry_window": window}


def _validate_query_filters(
    *,
    category: Any,
    state: Any,
    review_state: Any,
    needs_review: Any,
    expiry_from: Any,
    expiry_to: Any,
    expiry_window: Any,
    tax_year: Any,
    tag: Any,
    reminders_enabled: Any,
    trash: Any,
) -> dict[str, Any]:
    out = _validate_state_filters(
        state=state, review_state=review_state, needs_review=needs_review
    )
    out.update(
        _validate_expiry_query_filters(
            expiry_from=expiry_from,
            expiry_to=expiry_to,
            expiry_window=expiry_window,
        )
    )
    out["category"] = (
        None
        if category is None
        else _validate_category(category, error_code="invalid_filter")
    )
    out["tax_year"] = (
        None
        if tax_year is None
        else _validate_tax_year(tax_year, error_code="invalid_filter")
    )
    out["tag"] = (
        None
        if tag is None
        else _validate_clean_string(
            tag, max_chars=MAX_TAG_CHARS, error_code="invalid_filter"
        )
    )
    if reminders_enabled is not None and type(reminders_enabled) is not bool:
        raise DomainValidationError("invalid_filter")
    if type(trash) is not bool:
        raise DomainValidationError("invalid_filter")
    out["reminders_enabled"] = reminders_enabled
    out["trash"] = trash
    return out


@dataclass(frozen=True, slots=True)
class DocumentQuery:
    """Validated public list/search query and filter contract (redacted repr)."""

    q: str | None = None
    category: Category | None = None
    state: DocumentState | None = None
    review_state: ReviewState | None = None
    needs_review: bool | None = None
    expiry_from: str | None = None
    expiry_to: str | None = None
    expiry_window: ExpiryWindow | None = None
    tax_year: int | None = None
    tag: str | None = None
    reminders_enabled: bool | None = None
    trash: bool = False
    limit: int = DEFAULT_LIST_LIMIT
    cursor: str | None = None

    def __post_init__(self) -> None:
        if self.q is not None:
            parse_search_query(self.q)
            normalized_q = self.q.strip()
            object.__setattr__(self, "q", normalized_q if normalized_q else None)
        validated = _validate_query_filters(
            category=self.category,
            state=self.state,
            review_state=self.review_state,
            needs_review=self.needs_review,
            expiry_from=self.expiry_from,
            expiry_to=self.expiry_to,
            expiry_window=self.expiry_window,
            tax_year=self.tax_year,
            tag=self.tag,
            reminders_enabled=self.reminders_enabled,
            trash=self.trash,
        )
        for key, value in validated.items():
            object.__setattr__(self, key, value)
        limit, cursor = _validate_query_pagination(self.limit, self.cursor)
        object.__setattr__(self, "limit", limit)
        object.__setattr__(self, "cursor", cursor)

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> DocumentQuery:
        if not isinstance(payload, Mapping):
            raise DomainValidationError("invalid_filter")
        unknown = [
            key
            for key in payload
            if type(key) is not str or key not in ALLOWED_QUERY_FIELDS
        ]
        if unknown:
            raise DomainValidationError("invalid_filter")
        return cls(**dict(payload))

    def __repr__(self) -> str:
        return (
            f"DocumentQuery(has_q={self.q is not None}, trash={self.trash}, "
            f"limit={self.limit}, has_cursor={self.cursor is not None})"
        )

    __str__ = __repr__


def coerce_query(query: DocumentQuery | Mapping[str, Any] | None) -> DocumentQuery:
    if query is None:
        return DocumentQuery()
    if isinstance(query, DocumentQuery):
        return query
    if isinstance(query, Mapping):
        return DocumentQuery.from_mapping(query)
    raise DomainValidationError("invalid_filter")


def _encode_cursor_payload(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("ascii")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor_payload(cursor: str) -> dict[str, Any]:
    if (
        type(cursor) is not str
        or not cursor
        or len(cursor) > MAX_CURSOR_CHARS
        or not cursor.isascii()
    ):
        raise DomainValidationError("invalid_pagination")
    pad = "=" * ((4 - len(cursor) % 4) % 4)
    failed = False
    parsed: Any = None
    try:
        raw = base64.urlsafe_b64decode((cursor + pad).encode("ascii"))
        parsed = json.loads(raw.decode("ascii"))
    except ValueError, UnicodeDecodeError:
        failed = True
    if failed or type(parsed) is not dict:
        raise DomainValidationError("invalid_pagination")
    return parsed


def encode_list_cursor(updated_at: str, doc_id: str) -> str:
    """Encode a keyset cursor for empty-query list mode."""
    return _encode_cursor_payload({"m": "l", "u": updated_at, "i": doc_id})


def decode_list_cursor(cursor: str) -> tuple[str, str]:
    """Decode and strictly validate a list-mode keyset cursor `(updated_at, doc_id)`."""
    payload = _decode_cursor_payload(cursor)
    if set(payload.keys()) != {"m", "u", "i"} or payload["m"] != "l":
        raise DomainValidationError("invalid_pagination")
    updated_at = payload["u"]
    doc_id = payload["i"]
    if (
        type(updated_at) is not str
        or _UTC_TS_RE.fullmatch(updated_at) is None
        or type(doc_id) is not str
        or _DOC_ID_RE.fullmatch(doc_id) is None
    ):
        raise DomainValidationError("invalid_pagination")
    return updated_at, doc_id


def encode_search_cursor(offset: int) -> str:
    """Encode a bounded offset cursor for ranked blind-index search mode."""
    return _encode_cursor_payload({"m": "s", "o": offset})


def decode_search_cursor(cursor: str) -> int:
    """Decode and strictly validate a search-mode offset cursor."""
    payload = _decode_cursor_payload(cursor)
    if set(payload.keys()) != {"m", "o"} or payload["m"] != "s":
        raise DomainValidationError("invalid_pagination")
    offset = payload["o"]
    if type(offset) is not int or not (0 <= offset <= MAX_SEARCH_CANDIDATES):
        raise DomainValidationError("invalid_pagination")
    return offset


def _check_effective_combinations(
    *,
    category: str | None,
    issue_date: str | None,
    expiry_date: str | None,
    tax_year: int | None,
) -> None:
    if issue_date is not None and expiry_date is not None and expiry_date < issue_date:
        raise DomainValidationError("expiry_before_issue")
    if expiry_date is not None and category not in EXPIRY_CATEGORIES:
        raise DomainValidationError("category_expiry_mismatch")
    if tax_year is not None and category != "tax_receipt":
        raise DomainValidationError("category_tax_year_mismatch")


def _has_unconfirmed_fields(
    *,
    category: str | None,
    issue_date: str | None,
    expiry_date: str | None,
    tax_year: int | None,
    confirmations: Mapping[str, bool],
) -> bool:
    if category is None or not confirmations.get("category", False):
        return True
    if issue_date is not None and not confirmations.get("issue_date", False):
        return True
    if expiry_date is not None and not confirmations.get("expiry_date", False):
        return True
    return bool(tax_year is not None and not confirmations.get("tax_year", False))


def _merge_confirmations(
    parsed_meta: DocumentMetadata,
    correction: DocumentCorrection,
    *,
    effective_category: str | None,
) -> dict[str, bool]:
    merged = parsed_meta.confirmations.to_dict()
    explicit = (
        dict(correction.confirmations)
        if not isinstance(correction.confirmations, _UnsetType)
        else {}
    )
    edited_confirmables = correction.supplied_fields() & CONFIRMABLE_FIELD_SET
    for field in edited_confirmables:
        if explicit.get(field) is False:
            raise DomainValidationError("invalid_confirmations")
        merged[field] = True
    for field, flag in explicit.items():
        if field == "category" and flag and effective_category is None:
            raise DomainValidationError("invalid_confirmations")
        merged[field] = flag
    return merged


def _resolve_corrected_states(
    *,
    current_state: DocumentState,
    current_review_state: ReviewState,
    current_needs_review: bool,
    touched_review_fields: bool,
    still_needs_review: bool,
) -> tuple[DocumentState, ReviewState, bool]:
    if current_state == "processing":
        return "processing", "none", current_needs_review
    if not touched_review_fields:
        if current_state == "needs_review" or current_state == "failed":
            return current_state, current_review_state, current_needs_review
        return current_state, current_review_state, current_needs_review
    if current_state == "failed":
        next_review: ReviewState = "pending" if still_needs_review else "reviewed"
        return "failed", next_review, still_needs_review
    if still_needs_review:
        return "needs_review", "pending", True
    return "ready", "reviewed", False


def _copy_non_review_corrections(
    next_meta: dict[str, Any], correction: DocumentCorrection
) -> None:
    if not isinstance(correction.display_name, _UnsetType):
        next_meta["display_name"] = correction.display_name
    if not isinstance(correction.tags, _UnsetType):
        next_meta["tags"] = list(correction.tags)
    if not isinstance(correction.reminders_enabled, _UnsetType):
        next_meta["reminders_enabled"] = correction.reminders_enabled


def _resolve_effective_confirmables(
    parsed: DocumentMetadata, correction: DocumentCorrection
) -> dict[str, Any]:
    effective: dict[str, Any] = {}
    for field in CONFIRMABLE_FIELDS:
        patch_val = getattr(correction, field)
        effective[field] = (
            getattr(parsed, field) if isinstance(patch_val, _UnsetType) else patch_val
        )
    return effective


def _write_confirmable_fields(
    next_meta: dict[str, Any],
    correction: DocumentCorrection,
    effective: Mapping[str, Any],
    confirmations: dict[str, bool],
) -> None:
    for field in CONFIRMABLE_FIELDS:
        if not isinstance(getattr(correction, field), _UnsetType):
            next_meta[field] = effective[field]
        elif confirmations[field] and field not in next_meta:
            next_meta[field] = None
    next_meta["confirmations"] = confirmations


def apply_correction_to_metadata(
    current_meta: Mapping[str, Any],
    correction: DocumentCorrection,
    *,
    current_state: DocumentState,
    current_review_state: ReviewState,
) -> tuple[dict[str, Any], DocumentState, ReviewState]:
    """Apply a validated correction to encrypted metadata with invariant & confirmation rules."""
    parsed = DocumentMetadata.from_stored(current_meta)
    next_meta: dict[str, Any] = copy.deepcopy(dict(current_meta))
    _copy_non_review_corrections(next_meta, correction)

    effective = _resolve_effective_confirmables(parsed, correction)
    touched_review = bool(correction.supplied_fields() & _REVIEW_CORRECTION_FIELDS)
    next_confirmations = _merge_confirmations(
        parsed, correction, effective_category=effective["category"]
    )
    if touched_review:
        _check_effective_combinations(
            category=effective["category"],
            issue_date=effective["issue_date"],
            expiry_date=effective["expiry_date"],
            tax_year=effective["tax_year"],
        )

    _write_confirmable_fields(next_meta, correction, effective, next_confirmations)
    still_needs_review = _has_unconfirmed_fields(
        category=effective["category"],
        issue_date=effective["issue_date"],
        expiry_date=effective["expiry_date"],
        tax_year=effective["tax_year"],
        confirmations=next_confirmations,
    )
    next_state, next_review, next_needs_review = _resolve_corrected_states(
        current_state=current_state,
        current_review_state=current_review_state,
        current_needs_review=parsed.needs_review,
        touched_review_fields=touched_review,
        still_needs_review=still_needs_review,
    )
    next_meta["needs_review"] = next_needs_review
    return next_meta, next_state, next_review


def prepare_reprocess_metadata(current_meta: Mapping[str, Any]) -> dict[str, Any]:
    """Preserve operator fields and confirmed values/flags; clear machine-owned state."""
    parsed = DocumentMetadata.from_stored(current_meta)
    confirmed_map = parsed.confirmations.to_dict()
    next_meta: dict[str, Any] = {}

    for key in _OPERATOR_PRESERVED_KEYS:
        if key in current_meta:
            next_meta[key] = copy.deepcopy(current_meta[key])

    next_confirmations: dict[str, bool] = {}
    for field in CONFIRMABLE_FIELDS:
        if confirmed_map[field]:
            next_meta[field] = copy.deepcopy(getattr(parsed, field))
            next_confirmations[field] = True
        else:
            next_confirmations[field] = False
    next_meta["confirmations"] = next_confirmations
    return next_meta


def _clear_unconfirmed_field(
    merged: dict[str, Any],
    merged_conf: dict[str, bool],
    field: str,
) -> None:
    merged[field] = None
    merged_conf[field] = False


def _drop_incompatible_dates(
    merged: dict[str, Any],
    merged_conf: dict[str, bool],
    prior_conf: Mapping[str, bool],
) -> None:
    issue = merged.get("issue_date")
    expiry = merged.get("expiry_date")
    if not (type(issue) is str and type(expiry) is str and expiry < issue):
        return
    if prior_conf.get("issue_date") and not prior_conf.get("expiry_date"):
        _clear_unconfirmed_field(merged, merged_conf, "expiry_date")
    elif prior_conf.get("expiry_date") and not prior_conf.get("issue_date"):
        _clear_unconfirmed_field(merged, merged_conf, "issue_date")


def _drop_incompatible_unconfirmed(
    merged: dict[str, Any],
    merged_conf: dict[str, bool],
    prior_conf: Mapping[str, bool],
) -> None:
    """Prevent machine proposals from creating impossible combos with confirmed fields."""
    cat = merged.get("category")
    if prior_conf.get("category"):
        if cat not in EXPIRY_CATEGORIES and not prior_conf.get("expiry_date"):
            _clear_unconfirmed_field(merged, merged_conf, "expiry_date")
        if cat != "tax_receipt" and not prior_conf.get("tax_year"):
            _clear_unconfirmed_field(merged, merged_conf, "tax_year")
    _drop_incompatible_dates(merged, merged_conf, prior_conf)


def reconcile_completed_metadata(
    current_meta: Mapping[str, Any],
    incoming_meta: Mapping[str, Any],
) -> dict[str, Any]:
    """Defense-in-depth preservation of prior confirmed fields on `complete_job`."""
    prior_conf_raw = current_meta.get("confirmations")
    if type(prior_conf_raw) is not dict:
        return dict(incoming_meta)
    prior_conf = {
        field: prior_conf_raw.get(field) is True for field in CONFIRMABLE_FIELDS
    }
    if not any(prior_conf.values()):
        return dict(incoming_meta)

    merged: dict[str, Any] = copy.deepcopy(dict(incoming_meta))
    inc_conf = merged.get("confirmations")
    merged_conf: dict[str, bool] = (
        {field: bool(inc_conf.get(field, False)) for field in CONFIRMABLE_FIELDS}
        if type(inc_conf) is dict
        else {field: False for field in CONFIRMABLE_FIELDS}
    )
    for field in CONFIRMABLE_FIELDS:
        if prior_conf[field] and field in current_meta:
            merged[field] = copy.deepcopy(current_meta[field])
            merged_conf[field] = True
    _drop_incompatible_unconfirmed(merged, merged_conf, prior_conf)
    merged["confirmations"] = merged_conf
    return merged


def _matches_expiry_window(
    expiry_date: str,
    window: ExpiryWindow | None,
    *,
    reference_date: date,
) -> bool:
    if window is None or window == "has_expiry":
        return True
    days_until = (date.fromisoformat(expiry_date) - reference_date).days
    if window == "expired":
        return days_until <= 0
    return 0 < days_until <= _WINDOW_DAYS[window]


def _matches_expiry_filters(
    expiry_date: str | None,
    query: DocumentQuery,
    *,
    reference_date: date,
) -> bool:
    has_filter = any(
        val is not None
        for val in (query.expiry_from, query.expiry_to, query.expiry_window)
    )
    if not has_filter:
        return True
    if expiry_date is None:
        return False
    if query.expiry_from is not None and expiry_date < query.expiry_from:
        return False
    if query.expiry_to is not None and expiry_date > query.expiry_to:
        return False
    return _matches_expiry_window(
        expiry_date, query.expiry_window, reference_date=reference_date
    )


def _matches_state_filters(state: str, review_state: str, query: DocumentQuery) -> bool:
    if query.state is not None and state != query.state:
        return False
    if query.review_state is not None and review_state != query.review_state:
        return False
    if query.needs_review is not None:
        return (review_state == "pending") == query.needs_review
    return True


def _matches_metadata_filters(metadata: DocumentMetadata, query: DocumentQuery) -> bool:
    if query.category is not None and metadata.category != query.category:
        return False
    if query.tax_year is not None and metadata.tax_year != query.tax_year:
        return False
    if (
        query.reminders_enabled is not None
        and metadata.reminders_enabled != query.reminders_enabled
    ):
        return False
    if query.tag is None:
        return True
    target = query.tag.casefold()
    return any(t.casefold() == target for t in metadata.tags)


def matches_post_decrypt_filters(
    *,
    state: str,
    review_state: str,
    metadata: DocumentMetadata,
    query: DocumentQuery,
    reference_date: date,
) -> bool:
    """Evaluate all structured filters after decrypting one candidate's metadata."""
    return (
        _matches_state_filters(state, review_state, query)
        and _matches_metadata_filters(metadata, query)
        and _matches_expiry_filters(
            metadata.expiry_date, query, reference_date=reference_date
        )
    )


def validate_text_range_params(
    *,
    page: int | None,
    offset: int,
    limit: int,
) -> None:
    """Validate bounded page/offset/limit arguments before reading document text."""
    if page is not None and (
        type(page) is not int or not (1 <= page <= MAX_PAGE_NUMBER)
    ):
        raise DomainValidationError("invalid_text_range")
    if type(offset) is not int or not (0 <= offset <= MAX_TEXT_OFFSET):
        raise DomainValidationError("invalid_text_range")
    if type(limit) is not int or not (1 <= limit <= MAX_TEXT_LIMIT):
        raise DomainValidationError("invalid_text_range")


def _extract_page_slices(
    full_text: str,
    ocr_summary: OCRSummary | None,
) -> tuple[str, ...] | None:
    """Reconstruct per-page text slices from OCR `char_count` telemetry when exact."""
    if ocr_summary is None or not ocr_summary.pages:
        return None
    slices: list[str] = []
    pos = 0
    seen_non_empty = False
    for page in ocr_summary.pages:
        if page.char_count == 0:
            slices.append("")
            continue
        if seen_non_empty:
            if full_text[pos : pos + 2] != "\n\n":
                return None
            pos += 2
        end = pos + page.char_count
        if end > len(full_text):
            return None
        slices.append(full_text[pos:end])
        pos = end
        seen_non_empty = True
    if pos != len(full_text):
        return None
    return tuple(slices)


def slice_document_text(
    *,
    doc_id: str,
    version: int,
    text: str | None,
    metadata: DocumentMetadata,
    page: int | None,
    offset: int,
    limit: int,
) -> DocumentTextRange:
    """Slice bounded OCR text by optional 1-based page, offset, and character cap."""
    validate_text_range_params(page=page, offset=offset, limit=limit)
    truncated = metadata.ocr.truncated if metadata.ocr is not None else False
    if text is None:
        if page is not None:
            raise DomainValidationError("invalid_text_range")
        return DocumentTextRange(
            document_id=doc_id,
            version=version,
            page=None,
            page_count=metadata.ocr.page_count if metadata.ocr is not None else 0,
            offset=offset,
            limit=limit,
            total_chars=0,
            returned_chars=0,
            has_more=False,
            next_offset=None,
            truncated=truncated,
            text=None,
        )

    page_slices = _extract_page_slices(text, metadata.ocr)
    page_count = len(page_slices) if page_slices is not None else 1
    if page is not None:
        if page > page_count:
            raise DomainValidationError("invalid_text_range")
        target_text = page_slices[page - 1] if page_slices is not None else text
    else:
        target_text = text

    total_chars = len(target_text)
    sliced = target_text[offset : offset + limit]
    end_pos = offset + len(sliced)
    has_more = end_pos < total_chars
    return DocumentTextRange(
        document_id=doc_id,
        version=version,
        page=page,
        page_count=page_count,
        offset=offset,
        limit=limit,
        total_chars=total_chars,
        returned_chars=len(sliced),
        has_more=has_more,
        next_offset=end_pos if has_more else None,
        truncated=truncated,
        text=sliced,
    )


def validate_retention_params(
    *,
    now: datetime | None,
    retention_days: int,
    limit: int,
) -> tuple[datetime, datetime]:
    """Validate trash retention arguments and return `(now_utc, cutoff_utc)`."""
    if type(retention_days) is not int or not (
        1 <= retention_days <= MAX_RETENTION_DAYS
    ):
        raise DomainValidationError("invalid_retention")
    if type(limit) is not int or not (1 <= limit <= MAX_PURGE_BATCH):
        raise DomainValidationError("invalid_retention")
    if now is None:
        now_utc = datetime.now(UTC)
    elif not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise DomainValidationError("invalid_retention")
    else:
        now_utc = now.astimezone(UTC)
    return now_utc, now_utc - timedelta(days=retention_days)
