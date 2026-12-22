"""Annual tax year summary, safe naming, CSV index, and streaming ZIP writer (NM-268 R6).

Design and security invariants:
- No plaintext temp files (`NamedTemporaryFile` / `SpooledTemporaryFile`), no
  artifacts, no packet table, and no external ZIP dependency.
- Standard-library forward-only `ZIP_STORED` writer with data descriptors
  (`flags = 0x0808`) and a strictly bounded in-memory central directory.
- At most one decrypted original (<= 25 MiB) is resident in memory at a time
  and is released before the next document is opened.
- Each original is authenticated at its exact planned document version before
  its local file header is emitted; corruption or concurrent mutation aborts
  cleanly without emitting that entry, `index.csv`, or the EOCD record.
- Entry names are stable generic ASCII names derived solely from category,
  opaque document id, and safe MIME extension, with traversal and duplicate
  (case-insensitive) collision checks; sender filenames are never used.
- `index.csv` is deterministic UTF-8 (RFC 4180 CRLF), uses a conservative
  metadata allowlist (no OCR, original filename, document numbers, or paths),
  and neutralizes spreadsheet formula-injection prefixes.
- Summary copy never claims filing completeness and enforces explicit review-gap
  acknowledgement whenever `needs_review` or `unassigned` documents exist.
"""

from __future__ import annotations

import csv
import io
import re
import struct
import zlib
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

from .errors import DomainValidationError, VaultCorruptionError, VaultError
from .models import ConfirmationFlags, DocumentState, ReviewState, parse_utc_timestamp
from .rules import ALLOWED_CATEGORIES, MAX_TAX_YEAR, MIN_TAX_YEAR, Category
from .store import (
    ALLOWED_MIMES,
    MAX_DOCUMENT_BYTES,
    DocumentStore,
    TaxMetadataRecord,
)
from .vault import GCM_TAG_BYTES

TaxBucket = Literal["included", "needs_review", "unassigned"]
TAX_BUCKETS: tuple[TaxBucket, ...] = ("included", "needs_review", "unassigned")
_TAX_BUCKET_SET: frozenset[str] = frozenset(TAX_BUCKETS)

TAX_INDEX_ENTRY_NAME = "index.csv"
TAX_SCOPE_NOTICE = (
    "Lists documents assigned to this year in the local vault. "
    "Review gaps and missing records must be verified by the operator."
)
DEFAULT_TAX_SUMMARY_LIMIT = 200
MAX_TAX_SUMMARY_LIMIT = 500
MAX_TAX_SUMMARY_OFFSET = 100_000
MAX_TAX_SCAN_ROWS = 5_000
MAX_TAX_EXPORT_DOCUMENTS = 1_000
MAX_TAX_EXPORT_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB (strictly below 4 GiB ZIP32)
MAX_CENTRAL_DIRECTORY_BYTES = 512 * 1024  # 512 KiB in-memory CD cap
ZIP_STREAM_CHUNK_BYTES = 64 * 1024  # 64 KiB streaming chunks
_TAX_SCAN_BATCH_SIZE = 64

# Prior-year annual tax packet reminder window starts February 1 of the following year
# (after the Jan 31 issuer deadline for T4/W-2/1099 slips).
TAX_REMINDER_MONTH = 2
TAX_REMINDER_DAY = 1

TAX_EXPORT_ERROR_CODES: frozenset[str] = frozenset(
    {
        "review_gaps_unacknowledged",
        "tax_export_limit_exceeded",
    }
)

TAX_INDEX_CSV_COLUMNS: tuple[str, ...] = (
    "entry_name",
    "document_id",
    "category",
    "display_name",
    "issue_date",
    "expiry_date",
    "tax_year",
    "review_state",
    "source_kind",
    "created_date",
)

SAFE_MIME_EXTENSIONS: dict[str, str] = {
    "application/pdf": "pdf",
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/heic": "heic",
    "image/heif": "heif",
}
assert frozenset(SAFE_MIME_EXTENSIONS) == ALLOWED_MIMES

_DOC_ID_RE = re.compile(r"^doc_[0-9a-f]{32}$")
_SAFE_ZIP_ENTRY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_CSV_FORMULA_AFTER_WS = ("=", "+", "-", "@")

_ZIP_LOCAL_HEADER_SIG = b"PK\x03\x04"
_ZIP_DATA_DESCRIPTOR_SIG = b"PK\x07\x08"
_ZIP_CENTRAL_DIR_SIG = b"PK\x01\x02"
_ZIP_EOCD_SIG = b"PK\x05\x06"
_ZIP_VERSION_NEEDED = 20
_ZIP_VERSION_MADE_BY = (3 << 8) | 20  # Unix host + ZIP 2.0
_ZIP_FLAGS_DATA_DESCRIPTOR_UTF8 = 0x0808  # bit 3 (data descriptor) | bit 11 (UTF-8)
_ZIP_METHOD_STORED = 0
_ZIP_EXTERNAL_ATTR_FILE = 0o100644 << 16
_ZIP_LOCAL_HEADER_FIXED_BYTES = 30
_ZIP_DATA_DESCRIPTOR_BYTES = 16
_ZIP_CD_FIXED_BYTES = 46
_ZIP_EOCD_BYTES = 22
assert _ZIP_LOCAL_HEADER_FIXED_BYTES == struct.calcsize("<4sHHHHHIIIHH")
assert _ZIP_DATA_DESCRIPTOR_BYTES == struct.calcsize("<4sIII")
assert _ZIP_CD_FIXED_BYTES == struct.calcsize("<4sHHHHHHIIIHHHHHII")
assert _ZIP_EOCD_BYTES == struct.calcsize("<4sHHHHIIH")
_ZIP32_MAX_U16 = 0xFFFF
_ZIP32_MAX_U32 = 0xFFFFFFFF


class TaxExportBlockedError(VaultError):
    """Fixed, content-free error when a tax export precondition fails closed."""

    def __init__(self, code: str) -> None:
        if type(code) is not str or code not in TAX_EXPORT_ERROR_CODES:
            raise ValueError("unsupported tax export error code")
        super().__init__(code)


def validate_tax_year(year: Any) -> int:
    """Validate an integer calendar tax year within `[MIN_TAX_YEAR, MAX_TAX_YEAR]`."""
    if type(year) is not int or not (MIN_TAX_YEAR <= year <= MAX_TAX_YEAR):
        raise DomainValidationError("invalid_tax_year")
    return year


def validate_tax_summary_limit(limit: Any) -> int:
    """Validate a bounded per-bucket row limit for `GET /documents/api/tax/{year}`."""
    if type(limit) is not int or not (1 <= limit <= MAX_TAX_SUMMARY_LIMIT):
        raise DomainValidationError("invalid_pagination")
    return limit


def validate_tax_bucket(bucket: Any) -> TaxBucket:
    """Validate a single tax summary bucket selector."""
    if type(bucket) is not str or bucket not in _TAX_BUCKET_SET:
        raise DomainValidationError("invalid_filter")
    return bucket  # type: ignore[return-value]


def validate_tax_summary_offset(offset: Any) -> int:
    """Validate a bounded non-negative per-bucket offset for tax summary paging."""
    if type(offset) is not int or not (0 <= offset <= MAX_TAX_SUMMARY_OFFSET):
        raise DomainValidationError("invalid_pagination")
    return offset


def safe_tax_download_filename(year: int) -> str:
    """Return the safe generic ZIP attachment filename containing only the year."""
    validated = validate_tax_year(year)
    return f"tax-packet-{validated}.zip"


def validate_zip_entry_name(name: str) -> str:
    """Validate a flat ASCII ZIP entry name, rejecting traversal, paths, and controls."""
    if (
        type(name) is not str
        or not name
        or ".." in name
        or _SAFE_ZIP_ENTRY_RE.fullmatch(name) is None
    ):
        raise ValueError("unsafe zip entry name")
    return name


def safe_tax_entry_name(doc_id: str, category: str, mime: str) -> str:
    """Build a stable generic ZIP entry name from opaque id, category, and safe MIME."""
    ext = SAFE_MIME_EXTENSIONS.get(mime)
    if (
        type(doc_id) is not str
        or _DOC_ID_RE.fullmatch(doc_id) is None
        or type(category) is not str
        or category not in ALLOWED_CATEGORIES
        or ext is None
    ):
        raise VaultCorruptionError()
    candidate = f"{category}-{doc_id}.{ext}"
    try:
        return validate_zip_entry_name(candidate)
    except ValueError:
        raise VaultCorruptionError() from None


def sanitize_csv_cell(value: str) -> str:
    """Neutralize spreadsheet formula-injection prefixes while preserving UTF-8 text."""
    if not value:
        return ""
    stripped = value.lstrip(" \t\r\n")
    if value[0] in _CSV_FORMULA_PREFIXES or (
        stripped and stripped[0] in _CSV_FORMULA_AFTER_WS
    ):
        return "'" + value
    return value


def target_prior_tax_year(reference_date: date) -> int | None:
    """Return the prior calendar year when `reference_date` is on/after Feb 1."""
    if type(reference_date) is not date:
        raise ValueError("reference_date must be a date, not datetime")
    if (reference_date.month, reference_date.day) < (
        TAX_REMINDER_MONTH,
        TAX_REMINDER_DAY,
    ):
        return None
    prior_year = reference_date.year - 1
    if not (MIN_TAX_YEAR <= prior_year <= MAX_TAX_YEAR):
        return None
    return prior_year


@dataclass(frozen=True, slots=True)
class TaxYearCounts:
    """Exact active document counts across the three tax review buckets."""

    included: int
    needs_review: int
    unassigned: int
    scan_truncated: bool = False

    @property
    def total(self) -> int:
        return self.included + self.needs_review + self.unassigned

    @property
    def has_review_gaps(self) -> bool:
        return self.needs_review > 0 or self.unassigned > 0

    def to_dict(self) -> dict[str, int]:
        return {
            "included": self.included,
            "needs_review": self.needs_review,
            "unassigned": self.unassigned,
        }


@dataclass(frozen=True, slots=True)
class TaxDocumentItem:
    """Bounded public row for one document in a tax summary bucket (redacted repr)."""

    id: str
    bucket: TaxBucket
    state: DocumentState
    review_state: ReviewState
    version: int
    source_kind: str
    mime: str
    created_at: str
    updated_at: str
    last_error_code: str | None
    display_name: str | None
    category: Category | None
    issue_date: str | None
    expiry_date: str | None
    tax_year: int | None
    confirmations: ConfirmationFlags
    needs_review: bool
    reasons: tuple[str, ...]
    entry_name: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "state": self.state,
            "review_state": self.review_state,
            "version": self.version,
            "source_kind": self.source_kind,
            "mime": self.mime,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_error_code": self.last_error_code,
            "display_name": self.display_name,
            "category": self.category,
            "issue_date": self.issue_date,
            "expiry_date": self.expiry_date,
            "tax_year": self.tax_year,
            "confirmations": self.confirmations.to_dict(),
            "needs_review": self.needs_review,
            "reasons": list(self.reasons),
            "entry_name": self.entry_name,
        }

    def __repr__(self) -> str:
        return (
            f"TaxDocumentItem(id={self.id!r}, bucket={self.bucket!r}, "
            f"state={self.state!r}, review_state={self.review_state!r}, "
            f"version={self.version})"
        )

    __str__ = __repr__


@dataclass(frozen=True, slots=True)
class TaxYearSummary:
    """Annual tax summary response with exact counts and bounded rows (redacted repr)."""

    tax_year: int
    counts: TaxYearCounts
    limit: int
    included: tuple[TaxDocumentItem, ...]
    needs_review: tuple[TaxDocumentItem, ...]
    unassigned: tuple[TaxDocumentItem, ...]
    scope_notice: str = TAX_SCOPE_NOTICE
    bucket: TaxBucket | None = None
    offset: int = 0

    @property
    def has_review_gaps(self) -> bool:
        return self.counts.has_review_gaps

    def _bucket_truncated(self, name: TaxBucket, count: int, returned: int) -> bool:
        start = self.offset if self.bucket == name else 0
        return count > start + returned

    def to_dict(self) -> dict[str, Any]:
        return {
            "tax_year": self.tax_year,
            "scope_notice": self.scope_notice,
            "counts": self.counts.to_dict(),
            "has_review_gaps": self.has_review_gaps,
            "export_requires_acknowledgement": self.has_review_gaps,
            "limit": self.limit,
            "included": [item.to_dict() for item in self.included],
            "needs_review": [item.to_dict() for item in self.needs_review],
            "unassigned": [item.to_dict() for item in self.unassigned],
            "truncated": {
                "included": self._bucket_truncated(
                    "included", self.counts.included, len(self.included)
                ),
                "needs_review": self._bucket_truncated(
                    "needs_review", self.counts.needs_review, len(self.needs_review)
                ),
                "unassigned": self._bucket_truncated(
                    "unassigned", self.counts.unassigned, len(self.unassigned)
                ),
                "scan": self.counts.scan_truncated,
            },
        }

    def __repr__(self) -> str:
        return (
            f"TaxYearSummary(tax_year={self.tax_year}, "
            f"included={self.counts.included}, "
            f"needs_review={self.counts.needs_review}, "
            f"unassigned={self.counts.unassigned}, limit={self.limit})"
        )

    __str__ = __repr__


@dataclass(frozen=True, slots=True)
class TaxExportEntry:
    """One deterministic confirmed tax document scheduled for streaming ZIP export."""

    entry_name: str
    document_id: str
    version: int
    mime: str
    estimated_plaintext_bytes: int
    category: Category
    display_name: str | None
    issue_date: str | None
    expiry_date: str | None
    tax_year: int
    review_state: ReviewState
    source_kind: str
    created_at: str
    created_date: str

    def to_csv_row(self) -> tuple[str, ...]:
        return (
            sanitize_csv_cell(self.entry_name),
            sanitize_csv_cell(self.document_id),
            sanitize_csv_cell(self.category),
            sanitize_csv_cell(self.display_name or ""),
            sanitize_csv_cell(self.issue_date or ""),
            sanitize_csv_cell(self.expiry_date or ""),
            str(self.tax_year),
            sanitize_csv_cell(self.review_state),
            sanitize_csv_cell(self.source_kind),
            sanitize_csv_cell(self.created_date),
        )

    def __repr__(self) -> str:
        return (
            f"TaxExportEntry(document_id={self.document_id!r}, "
            f"version={self.version}, entry_name={self.entry_name!r})"
        )

    __str__ = __repr__


@dataclass(frozen=True, slots=True)
class TaxZipSizeBreakdown:
    """Exact deterministic byte breakdown of a complete streamed `ZIP_STORED` archive."""

    index_csv_bytes: int
    central_directory_offset: int
    central_directory_bytes: int
    total_archive_bytes: int


@dataclass(frozen=True, slots=True)
class TaxExportPlan:
    """Validated export manifest created before streaming any ZIP bytes."""

    tax_year: int
    counts: TaxYearCounts
    entries: tuple[TaxExportEntry, ...]
    estimated_total_bytes: int
    index_timestamp: str
    index_csv_bytes: int = 0
    central_directory_bytes: int = 0
    max_archive_bytes: int = MAX_TAX_EXPORT_BYTES
    max_cd_bytes: int = MAX_CENTRAL_DIRECTORY_BYTES

    @property
    def has_review_gaps(self) -> bool:
        return self.counts.has_review_gaps

    def __repr__(self) -> str:
        return (
            f"TaxExportPlan(tax_year={self.tax_year}, "
            f"entries={len(self.entries)}, has_review_gaps={self.has_review_gaps})"
        )

    __str__ = __repr__


def _is_included_for_year(record: TaxMetadataRecord, year: int) -> bool:
    meta = record.metadata
    if (
        meta.tax_year != year
        or meta.category != "tax_receipt"
        or not meta.confirmations.category
        or not meta.confirmations.tax_year
        or meta.needs_review
        or record.review_state == "pending"
    ):
        return False
    return record.state == "ready" or (
        record.state == "failed" and record.review_state == "reviewed"
    )


def _is_unassigned_tax_candidate(record: TaxMetadataRecord) -> bool:
    meta = record.metadata
    if meta.tax_year is not None:
        return False
    if meta.category == "tax_receipt":
        return True
    return not meta.confirmations.category and any(
        cand.category == "tax_receipt" and cand.score > 0 for cand in meta.candidates
    )


def classify_tax_document(record: TaxMetadataRecord, year: int) -> TaxBucket | None:
    """Classify one active document for calendar `year`, or None if unrelated."""
    meta = record.metadata
    if meta.tax_year is not None:
        if meta.tax_year != year:
            return None
        return "included" if _is_included_for_year(record, year) else "needs_review"
    return "unassigned" if _is_unassigned_tax_candidate(record) else None


def _build_tax_item(record: TaxMetadataRecord, bucket: TaxBucket) -> TaxDocumentItem:
    meta = record.metadata
    entry_name: str | None = None
    if bucket == "included":
        assert meta.category is not None
        entry_name = safe_tax_entry_name(record.id, meta.category, record.mime)
    return TaxDocumentItem(
        id=record.id,
        bucket=bucket,
        state=record.state,
        review_state=record.review_state,
        version=record.version,
        source_kind=record.source_kind,
        mime=record.mime,
        created_at=record.created_at,
        updated_at=record.updated_at,
        last_error_code=record.last_error_code,
        display_name=meta.display_name,
        category=meta.category,
        issue_date=meta.issue_date,
        expiry_date=meta.expiry_date,
        tax_year=meta.tax_year,
        confirmations=meta.confirmations,
        needs_review=meta.needs_review,
        reasons=meta.reasons,
        entry_name=entry_name,
    )


def _build_export_entry(record: TaxMetadataRecord) -> TaxExportEntry:
    meta = record.metadata
    if meta.category is None or meta.tax_year is None:
        raise VaultCorruptionError()
    plaintext_size = record.ciphertext_size - GCM_TAG_BYTES
    if plaintext_size < 0 or plaintext_size > MAX_DOCUMENT_BYTES:
        raise VaultCorruptionError()
    created_date = parse_utc_timestamp(record.created_at).date().isoformat()
    entry_name = safe_tax_entry_name(record.id, meta.category, record.mime)
    return TaxExportEntry(
        entry_name=entry_name,
        document_id=record.id,
        version=record.version,
        mime=record.mime,
        estimated_plaintext_bytes=plaintext_size,
        category=meta.category,
        display_name=meta.display_name,
        issue_date=meta.issue_date,
        expiry_date=meta.expiry_date,
        tax_year=meta.tax_year,
        review_state=record.review_state,
        source_kind=record.source_kind,
        created_at=record.created_at,
        created_date=created_date,
    )


def _iter_active_tax_records(
    store: DocumentStore,
    *,
    max_scan_rows: int | None,
) -> tuple[Iterator[TaxMetadataRecord], list[bool]]:
    """Yield active metadata records in deterministic order, tracking scan truncation."""
    truncated_flag = [False]

    def _gen() -> Iterator[TaxMetadataRecord]:
        after: tuple[str, str] | None = None
        scanned = 0
        while True:
            batch = store.list_active_tax_metadata_batch(
                after=after, limit=_TAX_SCAN_BATCH_SIZE
            )
            if not batch:
                break
            for record in batch:
                if max_scan_rows is not None and scanned >= max_scan_rows:
                    truncated_flag[0] = True
                    return
                scanned += 1
                yield record
            after = (batch[-1].created_at, batch[-1].id)
            if len(batch) < _TAX_SCAN_BATCH_SIZE:
                break

    return _gen(), truncated_flag


def _append_if_in_window(
    rows: list[TaxDocumentItem],
    *,
    record: TaxMetadataRecord,
    bucket: TaxBucket,
    bucket_index: int,
    selected_bucket: TaxBucket | None,
    offset: int,
    limit: int,
) -> None:
    if selected_bucket is not None and bucket != selected_bucket:
        return
    if bucket_index < offset or len(rows) >= limit:
        return
    rows.append(_build_tax_item(record, bucket))


def build_tax_year_summary(
    store: DocumentStore,
    year: int,
    *,
    limit: int = DEFAULT_TAX_SUMMARY_LIMIT,
    bucket: TaxBucket | None = None,
    offset: int = 0,
) -> TaxYearSummary:
    """Compute exact counts and bounded deterministic rows for one calendar tax year.

    Scans all active non-trashed documents in fixed-size metadata batches so
    bucket counts and review-gap flags remain exact at any vault size while
    retaining at most `limit` items per bucket (or one paged bucket window when
    `bucket` and `offset` are specified) in memory.
    """
    validated_year = validate_tax_year(year)
    validated_limit = validate_tax_summary_limit(limit)
    validated_bucket = validate_tax_bucket(bucket) if bucket is not None else None
    validated_offset = validate_tax_summary_offset(offset)
    if validated_offset > 0 and validated_bucket is None:
        raise DomainValidationError("invalid_pagination")

    bucket_rows: dict[TaxBucket, list[TaxDocumentItem]] = {
        "included": [],
        "needs_review": [],
        "unassigned": [],
    }
    bucket_counts: dict[TaxBucket, int] = {
        "included": 0,
        "needs_review": 0,
        "unassigned": 0,
    }

    records, _ = _iter_active_tax_records(store, max_scan_rows=None)
    for record in records:
        item_bucket = classify_tax_document(record, validated_year)
        if item_bucket is None:
            continue
        seen_index = bucket_counts[item_bucket]
        bucket_counts[item_bucket] = seen_index + 1
        _append_if_in_window(
            bucket_rows[item_bucket],
            record=record,
            bucket=item_bucket,
            bucket_index=seen_index,
            selected_bucket=validated_bucket,
            offset=validated_offset,
            limit=validated_limit,
        )

    counts = TaxYearCounts(
        included=bucket_counts["included"],
        needs_review=bucket_counts["needs_review"],
        unassigned=bucket_counts["unassigned"],
        scan_truncated=False,
    )
    return TaxYearSummary(
        tax_year=validated_year,
        counts=counts,
        limit=validated_limit,
        included=tuple(bucket_rows["included"]),
        needs_review=tuple(bucket_rows["needs_review"]),
        unassigned=tuple(bucket_rows["unassigned"]),
        bucket=validated_bucket,
        offset=validated_offset,
    )


def count_tax_year_buckets(store: DocumentStore, year: int) -> TaxYearCounts:
    """Count all active documents across the three tax buckets without bounding rows."""
    validated_year = validate_tax_year(year)
    included_count = 0
    review_count = 0
    unassigned_count = 0

    records, _ = _iter_active_tax_records(store, max_scan_rows=None)
    for record in records:
        bucket = classify_tax_document(record, validated_year)
        if bucket == "included":
            included_count += 1
        elif bucket == "needs_review":
            review_count += 1
        elif bucket == "unassigned":
            unassigned_count += 1

    return TaxYearCounts(
        included=included_count,
        needs_review=review_count,
        unassigned=unassigned_count,
        scan_truncated=False,
    )


def _check_entry_name_collisions(entries: Sequence[TaxExportEntry]) -> None:
    seen: set[str] = {TAX_INDEX_ENTRY_NAME.casefold()}
    for entry in entries:
        folded = entry.entry_name.casefold()
        if folded in seen:
            raise VaultCorruptionError()
        seen.add(folded)


def _resolve_int_bound(
    value: int | None,
    default: int,
    *,
    low: int,
    high: int | None,
    label: str,
) -> int:
    resolved = default if value is None else value
    if (
        type(resolved) is not int
        or resolved < low
        or (high is not None and resolved > high)
    ):
        raise ValueError(f"{label} out of range")
    return resolved


def _resolve_export_limits(
    *,
    max_scan_rows: int | None,
    max_documents: int | None,
    max_total_bytes: int | None,
    max_cd_bytes: int | None,
) -> tuple[int, int, int, int]:
    return (
        _resolve_int_bound(
            max_scan_rows, MAX_TAX_SCAN_ROWS, low=1, high=None, label="max_scan_rows"
        ),
        _resolve_int_bound(
            max_documents,
            MAX_TAX_EXPORT_DOCUMENTS,
            low=0,
            high=None,
            label="max_documents",
        ),
        _resolve_int_bound(
            max_total_bytes,
            MAX_TAX_EXPORT_BYTES,
            low=1,
            high=_ZIP32_MAX_U32,
            label="max_total_bytes",
        ),
        _resolve_int_bound(
            max_cd_bytes,
            MAX_CENTRAL_DIRECTORY_BYTES,
            low=64,
            high=_ZIP32_MAX_U32,
            label="max_cd_bytes",
        ),
    )


def calculate_tax_index_csv_bytes(entries: Sequence[TaxExportEntry]) -> int:
    """Return the exact deterministic UTF-8 byte length of `index.csv`."""
    total = len(_encode_csv_row(TAX_INDEX_CSV_COLUMNS))
    for entry in entries:
        total += len(_encode_csv_row(entry.to_csv_row()))
    return total


def _entry_zip_sizes(name: str, payload_bytes: int) -> tuple[int, int]:
    name_len = len(name.encode("utf-8", errors="strict"))
    local_bytes = (
        _ZIP_LOCAL_HEADER_FIXED_BYTES
        + name_len
        + payload_bytes
        + _ZIP_DATA_DESCRIPTOR_BYTES
    )
    cd_bytes = _ZIP_CD_FIXED_BYTES + name_len
    return local_bytes, cd_bytes


def calculate_tax_zip_size(entries: Sequence[TaxExportEntry]) -> TaxZipSizeBreakdown:
    """Compute exact deterministic complete ZIP byte counts for `entries` + `index.csv`."""
    cd_offset = 0
    cd_bytes = 0
    for entry in entries:
        local_len, entry_cd_len = _entry_zip_sizes(
            entry.entry_name, entry.estimated_plaintext_bytes
        )
        cd_offset += local_len
        cd_bytes += entry_cd_len

    index_csv_bytes = calculate_tax_index_csv_bytes(entries)
    index_local_len, index_cd_len = _entry_zip_sizes(
        TAX_INDEX_ENTRY_NAME, index_csv_bytes
    )
    cd_offset += index_local_len
    cd_bytes += index_cd_len

    return TaxZipSizeBreakdown(
        index_csv_bytes=index_csv_bytes,
        central_directory_offset=cd_offset,
        central_directory_bytes=cd_bytes,
        total_archive_bytes=cd_offset + cd_bytes + _ZIP_EOCD_BYTES,
    )


def _check_export_size_bounds(
    *,
    entry_count: int,
    size: TaxZipSizeBreakdown,
    max_total_bytes: int,
    max_cd_bytes: int,
) -> None:
    if (
        entry_count > _ZIP32_MAX_U16
        or size.index_csv_bytes > MAX_DOCUMENT_BYTES
        or size.central_directory_bytes > max_cd_bytes
        or size.central_directory_bytes > _ZIP32_MAX_U32
        or size.central_directory_offset > _ZIP32_MAX_U32
        or size.total_archive_bytes > max_total_bytes
        or size.total_archive_bytes > _ZIP32_MAX_U32
    ):
        raise TaxExportBlockedError("tax_export_limit_exceeded")


def _collect_export_candidates(
    store: DocumentStore,
    year: int,
    *,
    max_scan_rows: int,
    max_documents: int,
) -> tuple[TaxYearCounts, list[TaxExportEntry]]:
    entries: list[TaxExportEntry] = []
    included_count = 0
    review_count = 0
    unassigned_count = 0

    records, truncated_flag = _iter_active_tax_records(
        store, max_scan_rows=max_scan_rows
    )
    for record in records:
        bucket = classify_tax_document(record, year)
        if bucket == "included":
            included_count += 1
            if len(entries) <= max_documents:
                entries.append(_build_export_entry(record))
        elif bucket == "needs_review":
            review_count += 1
        elif bucket == "unassigned":
            unassigned_count += 1

    counts = TaxYearCounts(
        included=included_count,
        needs_review=review_count,
        unassigned=unassigned_count,
        scan_truncated=truncated_flag[0],
    )
    return counts, entries


def plan_tax_export(
    store: DocumentStore,
    year: int,
    *,
    acknowledge_review_gaps: bool = False,
    max_scan_rows: int | None = None,
    max_documents: int | None = None,
    max_total_bytes: int | None = None,
    max_cd_bytes: int | None = None,
) -> TaxExportPlan:
    """Validate preconditions and build a deterministic export manifest before streaming."""
    validated_year = validate_tax_year(year)
    if type(acknowledge_review_gaps) is not bool:
        raise DomainValidationError("invalid_filter")
    scan_limit, doc_limit, byte_limit, cd_limit = _resolve_export_limits(
        max_scan_rows=max_scan_rows,
        max_documents=max_documents,
        max_total_bytes=max_total_bytes,
        max_cd_bytes=max_cd_bytes,
    )

    counts, entries = _collect_export_candidates(
        store,
        validated_year,
        max_scan_rows=scan_limit,
        max_documents=doc_limit,
    )
    if counts.scan_truncated:
        raise TaxExportBlockedError("tax_export_limit_exceeded")
    if counts.has_review_gaps and not acknowledge_review_gaps:
        raise TaxExportBlockedError("review_gaps_unacknowledged")
    if len(entries) > doc_limit:
        raise TaxExportBlockedError("tax_export_limit_exceeded")
    _check_entry_name_collisions(entries)
    size = calculate_tax_zip_size(entries)
    _check_export_size_bounds(
        entry_count=len(entries) + 1,
        size=size,
        max_total_bytes=byte_limit,
        max_cd_bytes=cd_limit,
    )
    return TaxExportPlan(
        tax_year=validated_year,
        counts=counts,
        entries=tuple(entries),
        estimated_total_bytes=size.total_archive_bytes,
        index_timestamp=f"{validated_year}-12-31T00:00:00.000000Z",
        index_csv_bytes=size.index_csv_bytes,
        central_directory_bytes=size.central_directory_bytes,
        max_archive_bytes=byte_limit,
        max_cd_bytes=cd_limit,
    )


def _encode_csv_row(values: Sequence[str]) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(
        buf,
        dialect="excel",
        lineterminator="\r\n",
        quoting=csv.QUOTE_MINIMAL,
    )
    writer.writerow(values)
    return buf.getvalue().encode("utf-8", errors="strict")


def iter_tax_index_csv_chunks(
    entries: Sequence[TaxExportEntry],
    *,
    chunk_bytes: int = ZIP_STREAM_CHUNK_BYTES,
) -> Iterator[bytes]:
    """Stream deterministic UTF-8 RFC-4180 `index.csv` bytes in bounded chunks."""
    out = bytearray()
    out.extend(_encode_csv_row(TAX_INDEX_CSV_COLUMNS))
    for entry in entries:
        row_bytes = _encode_csv_row(entry.to_csv_row())
        if out and len(out) + len(row_bytes) > chunk_bytes:
            yield bytes(out)
            out.clear()
        out.extend(row_bytes)
    if out:
        yield bytes(out)
        out.clear()


def _utc_to_dos_datetime(timestamp: str) -> tuple[int, int]:
    dt = parse_utc_timestamp(timestamp)
    if dt.year < 1980:
        return 0, (0 << 9) | (1 << 5) | 1
    if dt.year > 2107:
        return (23 << 11) | (59 << 5) | 29, ((2107 - 1980) << 9) | (12 << 5) | 31
    dos_time = (dt.hour << 11) | (dt.minute << 5) | (dt.second // 2)
    dos_date = ((dt.year - 1980) << 9) | (dt.month << 5) | dt.day
    return dos_time, dos_date


@dataclass(frozen=True, slots=True)
class _CentralDirRecord:
    name_bytes: bytes
    dos_time: int
    dos_date: int
    crc32: int
    size: int
    local_header_offset: int


class StreamingZipWriter:
    """Forward-only stdlib `ZIP_STORED` writer with data descriptors and bounded CD.

    Never seeks, never writes temp files, and retains only compact per-entry
    central directory metadata (bounded by `max_entries` and `max_cd_bytes`).
    """

    def __init__(
        self,
        *,
        max_entries: int | None = None,
        max_entry_bytes: int | None = None,
        max_archive_bytes: int | None = None,
        max_cd_bytes: int | None = None,
        chunk_bytes: int | None = None,
    ) -> None:
        self._max_entries = _resolve_int_bound(
            max_entries,
            MAX_TAX_EXPORT_DOCUMENTS + 1,
            low=1,
            high=_ZIP32_MAX_U16,
            label="max_entries",
        )
        self._max_entry_bytes = _resolve_int_bound(
            max_entry_bytes,
            MAX_DOCUMENT_BYTES,
            low=1,
            high=_ZIP32_MAX_U32,
            label="max_entry_bytes",
        )
        self._max_archive_bytes = _resolve_int_bound(
            max_archive_bytes,
            MAX_TAX_EXPORT_BYTES,
            low=1,
            high=_ZIP32_MAX_U32,
            label="max_archive_bytes",
        )
        self._max_cd_bytes = _resolve_int_bound(
            max_cd_bytes,
            MAX_CENTRAL_DIRECTORY_BYTES,
            low=64,
            high=_ZIP32_MAX_U32,
            label="max_cd_bytes",
        )
        self._chunk_bytes = _resolve_int_bound(
            chunk_bytes,
            ZIP_STREAM_CHUNK_BYTES,
            low=1,
            high=None,
            label="chunk_bytes",
        )
        self._records: list[_CentralDirRecord] = []
        self._seen_names: set[str] = set()
        self._cd_bytes = 0
        self._offset = 0
        self._finalized = False
        self._aborted = False
        self._closed = False

    @property
    def entry_count(self) -> int:
        return len(self._records)

    @property
    def central_directory_bytes(self) -> int:
        return self._cd_bytes

    @property
    def bytes_written(self) -> int:
        return self._offset

    @property
    def is_closed(self) -> bool:
        return self._closed

    def _ensure_open(self, message: str) -> None:
        if self._closed or self._finalized or self._aborted:
            raise RuntimeError(message)

    def _prepare_entry(self, name: str) -> tuple[bytes, str]:
        self._ensure_open("zip writer is not open for new entries")
        safe_name = validate_zip_entry_name(name)
        folded = safe_name.casefold()
        if folded in self._seen_names:
            raise ValueError("duplicate zip entry name")
        name_bytes = safe_name.encode("utf-8", errors="strict")
        next_cd_bytes = self._cd_bytes + _ZIP_CD_FIXED_BYTES + len(name_bytes)
        if (
            len(self._records) >= self._max_entries
            or next_cd_bytes > self._max_cd_bytes
            or self._offset > _ZIP32_MAX_U32
        ):
            raise TaxExportBlockedError("tax_export_limit_exceeded")
        return name_bytes, folded

    def _advance_offset(self, delta: int, *, reserve: int = 0) -> None:
        next_offset = self._offset + delta
        projected = next_offset + reserve
        if (
            next_offset > self._max_archive_bytes
            or next_offset > _ZIP32_MAX_U32
            or projected > self._max_archive_bytes
            or projected > _ZIP32_MAX_U32
        ):
            self._aborted = True
            raise TaxExportBlockedError("tax_export_limit_exceeded")
        self._offset = next_offset

    def _iter_bounded_slices(self, chunks: Iterable[bytes]) -> Iterator[bytes]:
        for raw_chunk in chunks:
            if not raw_chunk:
                continue
            if len(raw_chunk) <= self._chunk_bytes:
                yield raw_chunk
            else:
                for start in range(0, len(raw_chunk), self._chunk_bytes):
                    yield raw_chunk[start : start + self._chunk_bytes]

    def stream_chunks(
        self,
        name: str,
        chunks: Iterable[bytes],
        *,
        created_at: str,
    ) -> Iterator[bytes]:
        """Yield local header, data chunks, and data descriptor for one stored entry."""
        name_bytes, folded = self._prepare_entry(name)
        dos_time, dos_date = _utc_to_dos_datetime(created_at)
        local_offset = self._offset
        local_header = (
            struct.pack(
                "<4sHHHHHIIIHH",
                _ZIP_LOCAL_HEADER_SIG,
                _ZIP_VERSION_NEEDED,
                _ZIP_FLAGS_DATA_DESCRIPTOR_UTF8,
                _ZIP_METHOD_STORED,
                dos_time,
                dos_date,
                0,
                0,
                0,
                len(name_bytes),
                0,
            )
            + name_bytes
        )
        self._seen_names.add(folded)
        self._advance_offset(len(local_header))
        yield local_header

        crc = 0
        entry_size = 0
        completed = False
        try:
            for piece in self._iter_bounded_slices(chunks):
                entry_size += len(piece)
                if entry_size > self._max_entry_bytes:
                    self._aborted = True
                    raise TaxExportBlockedError("tax_export_limit_exceeded")
                self._advance_offset(len(piece))
                crc = zlib.crc32(piece, crc) & 0xFFFFFFFF
                yield piece
            descriptor = struct.pack(
                "<4sIII",
                _ZIP_DATA_DESCRIPTOR_SIG,
                crc,
                entry_size,
                entry_size,
            )
            self._advance_offset(len(descriptor))
            yield descriptor
            completed = True
        finally:
            if not completed:
                self._aborted = True

        self._records.append(
            _CentralDirRecord(
                name_bytes=name_bytes,
                dos_time=dos_time,
                dos_date=dos_date,
                crc32=crc,
                size=entry_size,
                local_header_offset=local_offset,
            )
        )
        self._cd_bytes += _ZIP_CD_FIXED_BYTES + len(name_bytes)

    def stream_bytes(
        self,
        name: str,
        data: bytes,
        *,
        created_at: str,
    ) -> Iterator[bytes]:
        """Yield one in-memory entry in bounded chunks without copying the whole payload."""
        if len(data) > self._max_entry_bytes:
            self._aborted = True
            raise TaxExportBlockedError("tax_export_limit_exceeded")
        slices = (
            data[offset : offset + self._chunk_bytes]
            for offset in range(0, len(data), self._chunk_bytes)
        )
        yield from self.stream_chunks(name, slices, created_at=created_at)

    def _pack_cd_record(self, rec: _CentralDirRecord) -> bytes:
        return (
            struct.pack(
                "<4sHHHHHHIIIHHHHHII",
                _ZIP_CENTRAL_DIR_SIG,
                _ZIP_VERSION_MADE_BY,
                _ZIP_VERSION_NEEDED,
                _ZIP_FLAGS_DATA_DESCRIPTOR_UTF8,
                _ZIP_METHOD_STORED,
                rec.dos_time,
                rec.dos_date,
                rec.crc32,
                rec.size,
                rec.size,
                len(rec.name_bytes),
                0,
                0,
                0,
                0,
                _ZIP_EXTERNAL_ATTR_FILE,
                rec.local_header_offset,
            )
            + rec.name_bytes
        )

    def _pack_eocd(self, cd_size: int, cd_offset: int) -> bytes:
        return struct.pack(
            "<4sHHHHIIH",
            _ZIP_EOCD_SIG,
            0,
            0,
            len(self._records),
            len(self._records),
            cd_size,
            cd_offset,
            0,
        )

    def _validate_finish_bounds(self) -> int:
        cd_offset = self._offset
        cd_expected = self._cd_bytes
        if (
            cd_offset > _ZIP32_MAX_U32
            or cd_expected > _ZIP32_MAX_U32
            or len(self._records) > _ZIP32_MAX_U16
        ):
            self._aborted = True
            raise TaxExportBlockedError("tax_export_limit_exceeded")
        self._advance_offset(0, reserve=cd_expected + _ZIP_EOCD_BYTES)
        return cd_offset

    def _flush_trailer_chunk(self, buf: bytearray) -> bytes:
        self._advance_offset(len(buf))
        chunk = bytes(buf)
        buf.clear()
        return chunk

    def finish(self) -> Iterator[bytes]:
        """Yield the central directory and EOCD record, then release writer state."""
        self._ensure_open("zip writer cannot be finalized")
        buf = bytearray()
        try:
            cd_offset = self._validate_finish_bounds()
            cd_size = 0
            for rec in self._records:
                encoded = self._pack_cd_record(rec)
                cd_size += len(encoded)
                if cd_size > _ZIP32_MAX_U32:
                    self._aborted = True
                    raise TaxExportBlockedError("tax_export_limit_exceeded")
                if buf and len(buf) + len(encoded) > self._chunk_bytes:
                    yield self._flush_trailer_chunk(buf)
                buf.extend(encoded)
            eocd = self._pack_eocd(cd_size, cd_offset)
            if buf and len(buf) + len(eocd) > self._chunk_bytes:
                yield self._flush_trailer_chunk(buf)
            buf.extend(eocd)
            yield self._flush_trailer_chunk(buf)
            self._finalized = True
        finally:
            buf.clear()
            self.close()

    def close(self) -> None:
        """Release all retained central directory metadata and collision state."""
        self._closed = True
        self._records.clear()
        self._seen_names.clear()
        self._cd_bytes = 0


def _stream_single_entry(
    writer: StreamingZipWriter,
    entry: TaxExportEntry,
    original: bytes,
) -> Iterator[bytes]:
    entry_iter = writer.stream_bytes(
        entry.entry_name, original, created_at=entry.created_at
    )
    try:
        yield from entry_iter
    finally:
        entry_iter.close()


def iter_tax_zip_bytes(
    store: DocumentStore,
    plan: TaxExportPlan,
    *,
    first_original: bytes | None = None,
    writer: StreamingZipWriter | None = None,
) -> Iterator[bytes]:
    """Stream one tax packet ZIP synchronously, keeping <=1 decrypted original resident."""
    zip_writer = (
        writer
        if writer is not None
        else StreamingZipWriter(
            max_entries=max(1, len(plan.entries) + 1),
            max_archive_bytes=plan.max_archive_bytes,
            max_cd_bytes=plan.max_cd_bytes,
        )
    )
    pending_first = first_original
    first_original = None
    current: bytes | None = None
    index_iter: Iterator[bytes] | None = None
    finish_iter: Iterator[bytes] | None = None
    try:
        for idx, entry in enumerate(plan.entries):
            if idx == 0 and pending_first is not None:
                current = pending_first
                pending_first = None
            else:
                current = store.open_original_for_version(
                    entry.document_id,
                    expected_version=entry.version,
                    expected_mime=entry.mime,
                )
            yield from _stream_single_entry(zip_writer, entry, current)
            current = None
        index_iter = zip_writer.stream_chunks(
            TAX_INDEX_ENTRY_NAME,
            iter_tax_index_csv_chunks(plan.entries),
            created_at=plan.index_timestamp,
        )
        yield from index_iter
        index_iter.close()
        index_iter = None
        finish_iter = zip_writer.finish()
        yield from finish_iter
        finish_iter.close()
        finish_iter = None
    finally:
        pending_first = None
        current = None
        if index_iter is not None:
            index_iter.close()
        if finish_iter is not None:
            finish_iter.close()
        zip_writer.close()


__all__ = [
    "DEFAULT_TAX_SUMMARY_LIMIT",
    "MAX_CENTRAL_DIRECTORY_BYTES",
    "MAX_TAX_EXPORT_BYTES",
    "MAX_TAX_EXPORT_DOCUMENTS",
    "MAX_TAX_SCAN_ROWS",
    "MAX_TAX_SUMMARY_LIMIT",
    "MAX_TAX_SUMMARY_OFFSET",
    "SAFE_MIME_EXTENSIONS",
    "TAX_BUCKETS",
    "TAX_EXPORT_ERROR_CODES",
    "TAX_INDEX_CSV_COLUMNS",
    "TAX_INDEX_ENTRY_NAME",
    "TAX_REMINDER_DAY",
    "TAX_REMINDER_MONTH",
    "TAX_SCOPE_NOTICE",
    "ZIP_STREAM_CHUNK_BYTES",
    "StreamingZipWriter",
    "TaxBucket",
    "TaxDocumentItem",
    "TaxExportBlockedError",
    "TaxExportEntry",
    "TaxExportPlan",
    "TaxYearCounts",
    "TaxYearSummary",
    "TaxZipSizeBreakdown",
    "build_tax_year_summary",
    "calculate_tax_index_csv_bytes",
    "calculate_tax_zip_size",
    "classify_tax_document",
    "count_tax_year_buckets",
    "iter_tax_index_csv_chunks",
    "iter_tax_zip_bytes",
    "plan_tax_export",
    "safe_tax_download_filename",
    "safe_tax_entry_name",
    "sanitize_csv_cell",
    "target_prior_tax_year",
    "validate_tax_bucket",
    "validate_tax_summary_limit",
    "validate_tax_summary_offset",
    "validate_tax_year",
    "validate_zip_entry_name",
]
