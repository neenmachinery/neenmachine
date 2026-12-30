"""Encrypted SQLite store and internal intake seam for the documents service.

All originals, metadata, and OCR text live exclusively as AES-256-GCM ciphertext
BLOBs inside `documents.db`. No plaintext temp files or sidecars are written.
"""

from __future__ import annotations

import fcntl
import hmac
import logging
import os
import re
import secrets
import sqlite3
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, BinaryIO, Literal

from nm_core.config import data_dir
from nm_core.db import BUSY_TIMEOUT, connect, transaction
from nm_core.keychain import UNAVAILABLE_KEY_STATUSES, KeyAdapter, KeyStatus

from .errors import (
    PROCESSING_ERROR_CODES,
    DocumentNotFoundError,
    DocumentStateError,
    DomainValidationError,
    InvalidIntakeError,
    JobConflictError,
    VaultCorruptionError,
    VaultNotReadyError,
    VersionConflictError,
    is_retryable_error_code,
)
from .keychain import default_key_adapter
from .keys import Readiness
from .models import (
    DEFAULT_TEXT_LIMIT,
    MAX_PURGE_BATCH,
    TRASH_RETENTION_DAYS,
    DocumentCorrection,
    DocumentDetail,
    DocumentListItem,
    DocumentListPage,
    DocumentMetadata,
    DocumentQuery,
    DocumentTextRange,
    ExpiredTrashPurgeResult,
    PurgeReceipt,
    apply_correction_to_metadata,
    coerce_correction,
    coerce_query,
    decode_list_cursor,
    decode_search_cursor,
    encode_list_cursor,
    encode_search_cursor,
    matches_post_decrypt_filters,
    parse_utc_timestamp,
    prepare_reprocess_metadata,
    purge_confirmation_token,
    reconcile_completed_metadata,
    slice_document_text,
    validate_retention_params,
    validate_text_range_params,
)
from .rules import MAX_TAX_YEAR, MIN_TAX_YEAR
from .search import (
    MAX_SEARCH_CANDIDATES,
    SearchSnippet,
    compute_blind_digests,
    evaluate_search_candidate,
    extract_document_terms,
    parse_search_query,
)
from .vault import (
    NONCE_BYTES,
    SCHEMA_VERSION,
    SealedBlob,
    SealedDocument,
    VaultCipher,
    decode_metadata,
    decode_text,
    encode_metadata,
    encode_source_ref,
    encode_text,
)

_LOG = logging.getLogger("nm_core.documents")

SERVICE_NAME = "documents"
MAX_DOCUMENT_BYTES = 25 * 1024 * 1024  # 25 MiB
MAX_JOB_ATTEMPTS = 3
RECOVERY_ERROR_CODE = "worker_interrupted"
_READ_CHUNK_BYTES = 64 * 1024
_MAX_SOURCE_REF_CHARS = 512
_LIST_DECRYPT_BATCH = 64
_MAX_LIST_SCAN_ROWS = 5_000
_META_SELECT_COLUMNS = (
    "d.id, d.state, d.review_state, d.created_at, d.updated_at, d.deleted_at, "
    "d.version, d.source_kind, d.mime, d.ciphertext_size, "
    "d.wrapped_dek, d.wrap_nonce, d.metadata_nonce, d.metadata_ciphertext, "
    "d.text_nonce, d.text_ciphertext, d.last_error_code, "
    "length(d.original_ciphertext) AS original_blob_len"
)
_TAX_META_SELECT_COLUMNS = (
    "d.id, d.state, d.review_state, d.created_at, d.updated_at, d.deleted_at, "
    "d.version, d.source_kind, d.mime, d.ciphertext_size, "
    "d.wrapped_dek, d.wrap_nonce, d.metadata_nonce, d.metadata_ciphertext, "
    "CASE WHEN d.text_nonce IS NULL THEN NULL ELSE 1 END AS text_nonce, "
    "CASE WHEN d.text_ciphertext IS NULL THEN NULL ELSE 1 END AS text_ciphertext, "
    "d.last_error_code, "
    "length(d.original_ciphertext) AS original_blob_len"
)

SourceKind = Literal["web", "imessage"]
DocumentState = Literal["processing", "ready", "needs_review", "failed"]
ReviewState = Literal["none", "pending", "reviewed"]
JobState = Literal["pending", "running", "done", "failed"]
ReminderReceiptStatus = Literal["emitted", "skipped"]

REMINDER_RECEIPT_STATUSES: frozenset[str] = frozenset({"emitted", "skipped"})
REMINDER_EXPIRY_THRESHOLDS: frozenset[str] = frozenset(
    {"180d", "90d", "30d", "7d", "expired"}
)
REMINDER_ALL_THRESHOLDS: frozenset[str] = REMINDER_EXPIRY_THRESHOLDS | frozenset(
    {"failed"}
)

ALLOWED_SOURCE_KINDS: frozenset[str] = frozenset({"web", "imessage"})
ALLOWED_MIMES: frozenset[str] = frozenset(
    {
        "application/pdf",
        "image/jpeg",
        "image/png",
        "image/webp",
        "image/heic",
        "image/heif",
    }
)
DOCUMENT_STATES: frozenset[str] = frozenset(
    {"processing", "ready", "needs_review", "failed"}
)
REVIEW_STATES: frozenset[str] = frozenset({"none", "pending", "reviewed"})
JOB_STATES: frozenset[str] = frozenset({"pending", "running", "done", "failed"})
_COMPLETION_DOCUMENT_STATES: frozenset[str] = frozenset({"ready", "needs_review"})

_DOC_ID_RE = re.compile(r"^doc_[0-9a-f]{32}$")
_ERROR_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_UNSET = object()

# Additive R5 schema for `reminder_receipts`: adds `status IN ('emitted', 'skipped')`
# (defaulting to `'emitted'` for backward compatibility) and makes `event_external_id`
# and `emitted_at` nullable for skipped thresholds while enforcing exact invariants.
# Upgrade/rollback notes:
# - Upgrade from pre-R5 rebuilds `reminder_receipts` in one `BEGIN IMMEDIATE`
#   transaction with `PRAGMA foreign_keys = ON`, copying all existing rows as
#   `status = 'emitted'` and preserving `ON DELETE CASCADE`.
# - Rollback to pre-R5 is safe (not a rollback floor): pre-R5 `CREATE TABLE IF NOT
#   EXISTS reminder_receipts` is a no-op, pre-R5 code never queries this table, and
#   `ON DELETE CASCADE` continues to remove both emitted and skipped rows on purge.
_REMINDER_RECEIPTS_DDL = """
    CREATE TABLE {table} (
        document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        document_version INTEGER NOT NULL CHECK (document_version >= 1),
        threshold TEXT NOT NULL CHECK (length(threshold) > 0),
        status TEXT NOT NULL DEFAULT 'emitted' CHECK (status IN ('emitted', 'skipped')),
        event_external_id TEXT UNIQUE,
        emitted_at TEXT,
        PRIMARY KEY (document_id, document_version, threshold),
        CHECK (
            (
                status = 'emitted'
                AND event_external_id IS NOT NULL
                AND length(event_external_id) > 0
                AND emitted_at IS NOT NULL
                AND length(emitted_at) > 0
            )
            OR (
                status = 'skipped'
                AND event_external_id IS NULL
                AND emitted_at IS NULL
            )
        )
    )
"""

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS vault_state (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        schema_version TEXT NOT NULL,
        recovery_acknowledged_at TEXT,
        self_test_nonce BLOB,
        self_test_ciphertext BLOB,
        CHECK (
            (
                recovery_acknowledged_at IS NULL
                AND self_test_nonce IS NULL
                AND self_test_ciphertext IS NULL
            )
            OR (
                recovery_acknowledged_at IS NOT NULL
                AND typeof(self_test_nonce) = 'blob'
                AND length(self_test_nonce) = 12
                AND typeof(self_test_ciphertext) = 'blob'
                AND length(self_test_ciphertext) >= 16
            )
        )
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS documents (
        id TEXT PRIMARY KEY,
        state TEXT NOT NULL CHECK (state IN ('processing', 'ready', 'needs_review', 'failed')),
        review_state TEXT NOT NULL CHECK (review_state IN ('none', 'pending', 'reviewed')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        deleted_at TEXT,
        version INTEGER NOT NULL CHECK (version >= 1),
        source_kind TEXT NOT NULL CHECK (source_kind IN ('web', 'imessage')),
        source_digest BLOB CHECK (
            source_digest IS NULL
            OR (typeof(source_digest) = 'blob' AND length(source_digest) = 32)
        ),
        mime TEXT NOT NULL,
        ciphertext_size INTEGER NOT NULL CHECK (ciphertext_size >= 16),
        wrapped_dek BLOB NOT NULL CHECK (typeof(wrapped_dek) = 'blob' AND length(wrapped_dek) >= 16),
        wrap_nonce BLOB NOT NULL CHECK (typeof(wrap_nonce) = 'blob' AND length(wrap_nonce) = 12),
        original_nonce BLOB NOT NULL CHECK (typeof(original_nonce) = 'blob' AND length(original_nonce) = 12),
        original_ciphertext BLOB NOT NULL CHECK (typeof(original_ciphertext) = 'blob' AND length(original_ciphertext) >= 16),
        metadata_nonce BLOB NOT NULL CHECK (typeof(metadata_nonce) = 'blob' AND length(metadata_nonce) = 12),
        metadata_ciphertext BLOB NOT NULL CHECK (typeof(metadata_ciphertext) = 'blob' AND length(metadata_ciphertext) >= 16),
        text_nonce BLOB,
        text_ciphertext BLOB,
        last_error_code TEXT,
        CHECK (
            (text_nonce IS NULL AND text_ciphertext IS NULL)
            OR (
                typeof(text_nonce) = 'blob'
                AND length(text_nonce) = 12
                AND typeof(text_ciphertext) = 'blob'
                AND length(text_ciphertext) >= 16
            )
        ),
        UNIQUE (source_kind, source_digest)
    )
    """,
    "CREATE INDEX IF NOT EXISTS documents_state_idx ON documents (state, deleted_at, updated_at)",
    "CREATE INDEX IF NOT EXISTS documents_deleted_at_idx ON documents (deleted_at, id)",
    """
    CREATE TABLE IF NOT EXISTS document_terms (
        document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        term_digest BLOB NOT NULL CHECK (typeof(term_digest) = 'blob' AND length(term_digest) = 32),
        PRIMARY KEY (document_id, term_digest)
    )
    """,
    "CREATE INDEX IF NOT EXISTS document_terms_digest_idx ON document_terms (term_digest, document_id)",
    """
    CREATE TABLE IF NOT EXISTS document_jobs (
        document_id TEXT PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
        state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'done', 'failed')),
        attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
        started_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS document_jobs_state_idx ON document_jobs (state, created_at, document_id)",
    "CREATE INDEX IF NOT EXISTS documents_active_created_idx ON documents (deleted_at, created_at, id)",
    _REMINDER_RECEIPTS_DDL.format(table="IF NOT EXISTS reminder_receipts"),
    # Additive R6 schema for annual prior-year tax reminder idempotency receipts
    # (content-free; never stores exported packet artifacts or document payloads).
    # Rollback to pre-R6 is safe: older code ignores this table and `inspect_db_state`
    # remains valid.
    """
    CREATE TABLE IF NOT EXISTS tax_reminder_receipts (
        tax_year INTEGER PRIMARY KEY CHECK (tax_year >= 1970 AND tax_year <= 2100),
        event_external_id TEXT NOT NULL UNIQUE CHECK (length(event_external_id) > 0),
        emitted_at TEXT NOT NULL CHECK (length(emitted_at) > 0)
    )
    """,
)


def _migrate_reminder_receipts(db: sqlite3.Connection) -> None:
    """Safely upgrade pre-R5 `reminder_receipts` in place inside a write transaction.

    Pre-R5 databases lack `status` and mark `event_external_id`/`emitted_at` NOT NULL.
    Rebuilding copies every existing row with `status = 'emitted'` and preserves the
    `ON DELETE CASCADE` foreign key to `documents(id)`. Idempotent once upgraded.
    """
    info = db.execute("PRAGMA table_info(reminder_receipts)").fetchall()
    cols = {row["name"]: row for row in info}
    if (
        "status" in cols
        and cols["status"]["notnull"] == 1
        and "event_external_id" in cols
        and cols["event_external_id"]["notnull"] == 0
        and "emitted_at" in cols
        and cols["emitted_at"]["notnull"] == 0
    ):
        sql_row = db.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'reminder_receipts'"
        ).fetchone()
        sql = sql_row[0] if sql_row is not None and sql_row[0] is not None else ""
        if "'skipped'" in sql and "'emitted'" in sql:
            return

    db.execute("DROP TABLE IF EXISTS reminder_receipts_new")
    db.execute(_REMINDER_RECEIPTS_DDL.format(table="reminder_receipts_new"))
    if "status" in cols:
        db.execute(
            """
            INSERT INTO reminder_receipts_new (
                document_id, document_version, threshold, status,
                event_external_id, emitted_at
            )
            SELECT document_id, document_version, threshold, status,
                   event_external_id, emitted_at
            FROM reminder_receipts
            """
        )
    else:
        db.execute(
            """
            INSERT INTO reminder_receipts_new (
                document_id, document_version, threshold, status,
                event_external_id, emitted_at
            )
            SELECT document_id, document_version, threshold, 'emitted',
                   event_external_id, emitted_at
            FROM reminder_receipts
            """
        )
    db.execute("DROP TABLE reminder_receipts")
    db.execute("ALTER TABLE reminder_receipts_new RENAME TO reminder_receipts")


def _validate_skipped_thresholds(
    emitted_threshold: str,
    skipped_thresholds: Sequence[str],
) -> tuple[str, ...]:
    deduped: list[str] = []
    seen: set[str] = set()
    for threshold in skipped_thresholds:
        if (
            emitted_threshold == "failed"
            or type(threshold) is not str
            or threshold not in REMINDER_EXPIRY_THRESHOLDS
            or threshold == emitted_threshold
        ):
            raise ValueError("invalid skipped reminder threshold")
        if threshold not in seen:
            seen.add(threshold)
            deduped.append(threshold)
    return tuple(deduped)


def _validate_reminder_receipt_inputs(
    doc_id: str,
    *,
    document_version: int,
    emitted_threshold: str,
    event_external_id: str,
    emitted_at: str,
    skipped_thresholds: Sequence[str],
) -> tuple[str, ...]:
    if type(doc_id) is not str or not _DOC_ID_RE.fullmatch(doc_id):
        raise ValueError("invalid document_id for reminder receipt")
    if type(document_version) is not int or document_version < 1:
        raise ValueError("document_version must be a positive integer")
    if (
        type(emitted_threshold) is not str
        or emitted_threshold not in REMINDER_ALL_THRESHOLDS
    ):
        raise ValueError("unsupported reminder threshold")
    expected_external_id = (
        f"failed:{doc_id}:{document_version}"
        if emitted_threshold == "failed"
        else f"expiry:{doc_id}:{document_version}:{emitted_threshold}"
    )
    if type(event_external_id) is not str or event_external_id != expected_external_id:
        raise ValueError("invalid reminder event_external_id")
    parse_utc_timestamp(emitted_at)
    return _validate_skipped_thresholds(emitted_threshold, skipped_thresholds)


def _validate_tax_year_key(tax_year: int) -> int:
    if type(tax_year) is not int or not (MIN_TAX_YEAR <= tax_year <= MAX_TAX_YEAR):
        raise ValueError("tax_year out of bounds")
    return tax_year


def _validate_tax_receipt_inputs(
    tax_year: int,
    *,
    event_external_id: str,
    emitted_at: str,
) -> int:
    year = _validate_tax_year_key(tax_year)
    if type(event_external_id) is not str or event_external_id != f"tax:{year}":
        raise ValueError("invalid tax reminder event_external_id")
    parse_utc_timestamp(emitted_at)
    return year


def _validate_tax_batch_args(
    after: tuple[str, str] | None,
    limit: int,
) -> None:
    if type(limit) is not int or not (1 <= limit <= _LIST_DECRYPT_BATCH * 4):
        raise DomainValidationError("invalid_pagination")
    if after is None:
        return
    if (
        type(after) is not tuple
        or len(after) != 2
        or type(after[0]) is not str
        or type(after[1]) is not str
        or _DOC_ID_RE.fullmatch(after[1]) is None
    ):
        raise DomainValidationError("invalid_pagination")
    parse_utc_timestamp(after[0])


@dataclass(frozen=True, slots=True)
class TaxReminderReceipt:
    """Durable content-free receipt for one emitted annual `tax:<year>` event."""

    tax_year: int
    event_external_id: str
    emitted_at: str


@dataclass(frozen=True, slots=True)
class TaxMetadataRecord:
    """Minimal decrypted metadata projection for tax classification (redacted repr)."""

    id: str
    state: DocumentState
    review_state: ReviewState
    version: int
    source_kind: str
    mime: str
    ciphertext_size: int
    created_at: str
    updated_at: str
    last_error_code: str | None
    metadata: DocumentMetadata

    def __repr__(self) -> str:
        return (
            f"TaxMetadataRecord(id={self.id!r}, state={self.state!r}, "
            f"review_state={self.review_state!r}, version={self.version})"
        )

    __str__ = __repr__


@dataclass(frozen=True, slots=True)
class IngestReceipt:
    """Operational receipt returned after intake (new or deduplicated)."""

    id: str
    state: str
    version: int
    created: bool


@dataclass(frozen=True, slots=True)
class DocumentSummary:
    """Operational fields only; contains no decrypted content."""

    id: str
    state: str
    review_state: str
    version: int
    source_kind: str
    mime: str
    ciphertext_size: int
    created_at: str
    updated_at: str
    deleted_at: str | None
    last_error_code: str | None


@dataclass(frozen=True, slots=True)
class DocumentRecord:
    """Full decrypted document returned to authorized internal callers."""

    summary: DocumentSummary
    original: bytes
    metadata: dict[str, Any]
    text: str | None


@dataclass(frozen=True, slots=True)
class JobRecord:
    """Durable processing job row paired with an ingested document."""

    document_id: str
    state: str
    attempts: int
    started_at: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class ClaimedJob:
    """Operational lease for one claimed processing job (content-free)."""

    document_id: str
    document_version: int
    mime: str
    attempts: int
    started_at: str
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class RecoveredJob:
    """Operational outcome for one orphaned running job repaired on restart."""

    document_id: str
    job_state: JobState
    document_state: DocumentState
    review_state: ReviewState
    attempts: int
    error_code: str


@dataclass(frozen=True, slots=True)
class JobFinishResult:
    """Atomic document + job operational state after finish publish."""

    document: DocumentSummary
    job: JobRecord


@dataclass(frozen=True, slots=True)
class ReprocessReceipt:
    """Atomic document + pending job operational state after queuing reprocess."""

    document: DocumentSummary
    job: JobRecord

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.document.id,
            "state": self.document.state,
            "review_state": self.document.review_state,
            "version": self.document.version,
            "updated_at": self.document.updated_at,
            "job_state": self.job.state,
            "job_attempts": self.job.attempts,
        }


@dataclass(frozen=True, slots=True)
class ReminderReceipt:
    """Durable emitted or skipped reminder receipt for one document version."""

    document_id: str
    document_version: int
    threshold: str
    status: ReminderReceiptStatus
    event_external_id: str | None
    emitted_at: str | None


@dataclass(frozen=True, slots=True)
class ReminderCandidate:
    """Minimal decrypted projection for local reminder/failure evaluation (redacted repr)."""

    document_id: str
    version: int
    state: DocumentState
    review_state: ReviewState
    last_error_code: str | None
    category: str | None
    expiry_date: str | None
    category_confirmed: bool
    expiry_date_confirmed: bool
    reminders_enabled: bool
    receipts: Mapping[str, ReminderReceiptStatus]

    def __repr__(self) -> str:
        return (
            f"ReminderCandidate(document_id={self.document_id!r}, "
            f"version={self.version}, state={self.state!r})"
        )

    __str__ = __repr__


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _new_doc_id() -> str:
    return f"doc_{secrets.token_hex(16)}"


def _validate_source_kind(source_kind: str) -> SourceKind:
    if type(source_kind) is not str or source_kind not in ALLOWED_SOURCE_KINDS:
        raise InvalidIntakeError("invalid_source_kind")
    return source_kind  # type: ignore[return-value]


def _validate_mime(mime: str) -> str:
    if type(mime) is not str:
        raise InvalidIntakeError("unsupported_mime")
    normalized = mime.strip().lower()
    if normalized not in ALLOWED_MIMES:
        raise InvalidIntakeError("unsupported_mime")
    return normalized


def _validate_source_ref(source_ref: str | None) -> str | None:
    if source_ref is None:
        return None
    if (
        type(source_ref) is not str
        or not source_ref.strip()
        or len(source_ref) > _MAX_SOURCE_REF_CHARS
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in source_ref)
    ):
        raise InvalidIntakeError("invalid_source_ref")
    encode_source_ref(source_ref)
    return source_ref


def _validate_state(state: DocumentState | None) -> DocumentState | None:
    if state is None:
        return None
    if type(state) is not str or state not in DOCUMENT_STATES:
        raise InvalidIntakeError("invalid_state")
    return state


def _validate_review_state(
    review_state: ReviewState | None,
) -> ReviewState | None:
    if review_state is None:
        return None
    if type(review_state) is not str or review_state not in REVIEW_STATES:
        raise InvalidIntakeError("invalid_review_state")
    return review_state


def _validate_error_code(
    last_error_code: str | None | object,
) -> str | None | object:
    if last_error_code is _UNSET or last_error_code is None:
        return last_error_code
    if type(last_error_code) is not str or not _ERROR_CODE_RE.fullmatch(
        last_error_code
    ):
        raise ValueError("last_error_code must be a fixed snake_case code")
    return last_error_code


def _validate_processing_error_code(error_code: str) -> str:
    if type(error_code) is not str or error_code not in PROCESSING_ERROR_CODES:
        raise ValueError("unsupported processing error code")
    return error_code


def _validate_completion_states(
    state: DocumentState,
    review_state: ReviewState,
) -> tuple[DocumentState, ReviewState]:
    if type(state) is not str or state not in _COMPLETION_DOCUMENT_STATES:
        raise InvalidIntakeError("invalid_state")
    expected_review: ReviewState = "none" if state == "ready" else "pending"
    if type(review_state) is not str or review_state != expected_review:
        raise InvalidIntakeError("invalid_review_state")
    return state, review_state


def _failure_target_states(
    will_retry: bool,
) -> tuple[JobState, DocumentState, ReviewState]:
    if will_retry:
        return "pending", "processing", "none"
    return "failed", "failed", "pending"


def _row_job(row: sqlite3.Row) -> JobRecord:
    return JobRecord(
        document_id=row["document_id"],
        state=row["state"],
        attempts=row["attempts"],
        started_at=row["started_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


@dataclass(frozen=True, slots=True)
class _NormalizedContentUpdate:
    metadata: dict[str, Any] | object
    text: str | None | object
    state: DocumentState | None
    review_state: ReviewState | None
    last_error_code: str | None | object

    def resolve(
        self,
        row: sqlite3.Row,
        current_meta: dict[str, Any],
        current_text: str | None,
    ) -> tuple[dict[str, Any], str | None, str, str, str | None]:
        next_meta = current_meta if self.metadata is _UNSET else self.metadata
        next_text = current_text if self.text is _UNSET else self.text
        next_state = row["state"] if self.state is None else self.state
        next_review = (
            row["review_state"] if self.review_state is None else self.review_state
        )
        next_error = (
            row["last_error_code"]
            if self.last_error_code is _UNSET
            else self.last_error_code
        )
        return (
            next_meta,  # type: ignore[return-value]
            next_text,  # type: ignore[return-value]
            next_state,
            next_review,
            next_error,  # type: ignore[return-value]
        )


def _normalize_content_update(
    *,
    expected_version: int,
    metadata: dict[str, Any] | object,
    text: str | None | object,
    state: DocumentState | None,
    review_state: ReviewState | None,
    last_error_code: str | None | object,
) -> _NormalizedContentUpdate:
    if type(expected_version) is not int or expected_version < 1:
        raise VersionConflictError()
    validated_state = _validate_state(state)
    validated_review = _validate_review_state(review_state)
    if metadata is not _UNSET:
        encode_metadata(metadata)  # type: ignore[arg-type]
    if text is not _UNSET and text is not None:
        encode_text(text)  # type: ignore[arg-type]
    validated_error = _validate_error_code(last_error_code)
    return _NormalizedContentUpdate(
        metadata=metadata,
        text=text,
        state=validated_state,
        review_state=validated_review,
        last_error_code=validated_error,
    )


def _read_body(
    body: bytes | bytearray | memoryview | BinaryIO,
    *,
    max_bytes: int = MAX_DOCUMENT_BYTES,
) -> bytes:
    """Read an intake payload into memory under a strict size cap; zero temp files."""
    if isinstance(body, (bytes, bytearray, memoryview)):
        data = bytes(body)
        if not data:
            raise InvalidIntakeError("empty_document")
        if len(data) > max_bytes:
            raise InvalidIntakeError("file_too_large")
        return data

    read = getattr(body, "read", None)
    if not callable(read):
        raise InvalidIntakeError("empty_document")

    buf = bytearray()
    while True:
        remaining = max_bytes + 1 - len(buf)
        chunk = read(min(_READ_CHUNK_BYTES, remaining))
        if not chunk:
            break
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise InvalidIntakeError("empty_document")
        if len(buf) + len(chunk) > max_bytes:
            raise InvalidIntakeError("file_too_large")
        buf.extend(chunk)
    if not buf:
        raise InvalidIntakeError("empty_document")
    return bytes(buf)


def _row_summary(row: sqlite3.Row) -> DocumentSummary:
    return DocumentSummary(
        id=row["id"],
        state=row["state"],
        review_state=row["review_state"],
        version=row["version"],
        source_kind=row["source_kind"],
        mime=row["mime"],
        ciphertext_size=row["ciphertext_size"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        deleted_at=row["deleted_at"],
        last_error_code=row["last_error_code"],
    )


def _row_sealed(row: sqlite3.Row) -> SealedDocument:
    original_ciphertext = row["original_ciphertext"]
    if type(original_ciphertext) is not bytes or row["ciphertext_size"] != len(
        original_ciphertext
    ):
        raise VaultCorruptionError()
    text_nonce = row["text_nonce"]
    text_ciphertext = row["text_ciphertext"]
    if (text_nonce is None) != (text_ciphertext is None):
        raise VaultCorruptionError()
    sealed_text = (
        SealedBlob(nonce=text_nonce, ciphertext=text_ciphertext)
        if text_nonce is not None
        else None
    )
    return SealedDocument(
        wrapped_dek=SealedBlob(nonce=row["wrap_nonce"], ciphertext=row["wrapped_dek"]),
        original=SealedBlob(
            nonce=row["original_nonce"], ciphertext=original_ciphertext
        ),
        metadata=SealedBlob(
            nonce=row["metadata_nonce"], ciphertext=row["metadata_ciphertext"]
        ),
        text=sealed_text,
    )


def _validate_meta_row_integrity(row: sqlite3.Row) -> None:
    if row["original_blob_len"] != row["ciphertext_size"]:
        raise VaultCorruptionError()
    if (row["text_nonce"] is None) != (row["text_ciphertext"] is None):
        raise VaultCorruptionError()


def _open_row_metadata_and_text(
    cipher: VaultCipher,
    row: sqlite3.Row,
    *,
    include_text: bool,
) -> tuple[dict[str, Any], str | None]:
    """Decrypt metadata (and optionally OCR text) without reading original BLOBs."""
    _validate_meta_row_integrity(row)
    doc_id = row["id"]
    version = row["version"]
    try:
        dek = cipher.unwrap_key(
            SealedBlob(nonce=row["wrap_nonce"], ciphertext=row["wrapped_dek"]),
            doc_id=doc_id,
            version=version,
        )
        raw_meta = cipher.open_field(
            dek,
            SealedBlob(
                nonce=row["metadata_nonce"], ciphertext=row["metadata_ciphertext"]
            ),
            doc_id=doc_id,
            field="metadata",
            version=version,
        )
        metadata = decode_metadata(raw_meta)
        text: str | None = None
        if include_text and row["text_nonce"] is not None:
            raw_text = cipher.open_field(
                dek,
                SealedBlob(nonce=row["text_nonce"], ciphertext=row["text_ciphertext"]),
                doc_id=doc_id,
                field="text",
                version=version,
            )
            text = decode_text(raw_text)
    except VaultCorruptionError:
        _LOG.error("documents: vault_corrupted")
        raise
    return metadata, text


def _replace_document_terms(
    db: sqlite3.Connection,
    cipher: VaultCipher,
    doc_id: str,
    metadata: Mapping[str, Any],
    text: str | None,
) -> int:
    """Atomically replace a document's blind-index terms inside the active write tx."""
    terms = extract_document_terms(metadata, text)
    digests = compute_blind_digests(cipher, terms)
    db.execute("DELETE FROM document_terms WHERE document_id = ?", (doc_id,))
    if digests:
        db.executemany(
            "INSERT INTO document_terms (document_id, term_digest) VALUES (?, ?)",
            [(doc_id, digest) for digest in digests],
        )
    return len(digests)


def _build_list_item(
    row: sqlite3.Row,
    metadata: DocumentMetadata,
    *,
    snippet: SearchSnippet | None = None,
) -> DocumentListItem:
    return DocumentListItem(
        id=row["id"],
        state=row["state"],
        review_state=row["review_state"],
        version=row["version"],
        source_kind=row["source_kind"],
        mime=row["mime"],
        ciphertext_size=row["ciphertext_size"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        deleted_at=row["deleted_at"],
        last_error_code=row["last_error_code"],
        has_text=row["text_ciphertext"] is not None,
        display_name=metadata.display_name,
        category=metadata.category,
        tags=metadata.tags,
        issue_date=metadata.issue_date,
        expiry_date=metadata.expiry_date,
        tax_year=metadata.tax_year,
        confirmations=metadata.confirmations,
        reminders_enabled=metadata.reminders_enabled,
        needs_review=metadata.needs_review,
        confidence=metadata.confidence,
        page_count=metadata.ocr.page_count if metadata.ocr is not None else None,
        snippet=snippet,
    )


def _build_detail(
    row: sqlite3.Row,
    job_row: sqlite3.Row | None,
    metadata: DocumentMetadata,
) -> DocumentDetail:
    return DocumentDetail(
        id=row["id"],
        state=row["state"],
        review_state=row["review_state"],
        version=row["version"],
        source_kind=row["source_kind"],
        mime=row["mime"],
        ciphertext_size=row["ciphertext_size"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        deleted_at=row["deleted_at"],
        last_error_code=row["last_error_code"],
        has_text=row["text_ciphertext"] is not None,
        job_state=job_row["state"] if job_row is not None else None,
        job_attempts=job_row["attempts"] if job_row is not None else None,
        metadata=metadata,
    )


def _build_operational_sql_clauses(
    query: DocumentQuery,
) -> tuple[list[str], list[Any]]:
    clauses: list[str] = [
        "d.deleted_at IS NOT NULL" if query.trash else "d.deleted_at IS NULL"
    ]
    params: list[Any] = []
    if query.state is not None:
        clauses.append("d.state = ?")
        params.append(query.state)
    if query.review_state is not None:
        clauses.append("d.review_state = ?")
        params.append(query.review_state)
    elif query.needs_review is True:
        clauses.append("d.review_state = 'pending'")
    elif query.needs_review is False:
        clauses.append("d.review_state != 'pending'")
    return clauses, params


def _validate_reference_date(reference_date: date | None) -> date:
    if reference_date is None:
        return datetime.now(UTC).date()
    if type(reference_date) is not date:
        raise DomainValidationError("invalid_filter")
    return reference_date


def _finalize_list_page(
    matches: list[DocumentListItem],
    *,
    limit: int,
    exhausted: bool,
    keyset: tuple[str, str] | None,
) -> DocumentListPage:
    if len(matches) > limit:
        page_items = tuple(matches[:limit])
        last = page_items[-1]
        return DocumentListPage(
            items=page_items,
            limit=limit,
            has_more=True,
            next_cursor=encode_list_cursor(last.updated_at, last.id),
        )
    if not exhausted and keyset is not None:
        return DocumentListPage(
            items=tuple(matches),
            limit=limit,
            has_more=True,
            next_cursor=encode_list_cursor(keyset[0], keyset[1]),
        )
    return DocumentListPage(
        items=tuple(matches),
        limit=limit,
        has_more=False,
        next_cursor=None,
    )


def _read_vault_state(
    db: sqlite3.Connection,
) -> tuple[str | None, SealedBlob | None]:
    row = db.execute(
        "SELECT schema_version, recovery_acknowledged_at, "
        "self_test_nonce, self_test_ciphertext "
        "FROM vault_state WHERE singleton = 1"
    ).fetchone()
    if row is None or row["schema_version"] != SCHEMA_VERSION:
        raise VaultCorruptionError()
    ack = row["recovery_acknowledged_at"]
    nonce = row["self_test_nonce"]
    ciphertext = row["self_test_ciphertext"]
    if ack is None:
        if nonce is not None or ciphertext is not None:
            raise VaultCorruptionError()
        return None, None
    if (
        type(nonce) is not bytes
        or len(nonce) != NONCE_BYTES
        or type(ciphertext) is not bytes
    ):
        raise VaultCorruptionError()
    return ack, SealedBlob(nonce=nonce, ciphertext=ciphertext)


@dataclass(frozen=True, slots=True)
class DbVaultState:
    """Read-only metadata snapshot of `documents.db` (never includes counts or ids)."""

    exists: bool
    schema_present: bool
    recovery_acknowledged: bool
    self_test: SealedBlob | None
    has_documents: bool
    corrupted: bool


def default_db_path() -> Path:
    """Return the default SQLite path for the documents vault database."""
    return data_dir() / SERVICE_NAME / f"{SERVICE_NAME}.db"


def inspect_db_state(db_path: Path) -> DbVaultState:
    """Inspect `vault_state` strictly read-only without creating or mutating DB files."""
    if not db_path.exists():
        return DbVaultState(
            exists=False,
            schema_present=False,
            recovery_acknowledged=False,
            self_test=None,
            has_documents=False,
            corrupted=False,
        )
    if not db_path.is_file():
        return DbVaultState(
            exists=True,
            schema_present=False,
            recovery_acknowledged=False,
            self_test=None,
            has_documents=False,
            corrupted=True,
        )
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT)) as db:
            db.row_factory = sqlite3.Row
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if "vault_state" not in tables:
                return DbVaultState(
                    exists=True,
                    schema_present=False,
                    recovery_acknowledged=False,
                    self_test=None,
                    has_documents=False,
                    corrupted="documents" in tables,
                )
            ack, self_test = _read_vault_state(db)
            has_documents = (
                "documents" in tables
                and db.execute("SELECT 1 FROM documents LIMIT 1").fetchone() is not None
            )
            if ack is None and has_documents:
                return DbVaultState(
                    exists=True,
                    schema_present=True,
                    recovery_acknowledged=False,
                    self_test=None,
                    has_documents=True,
                    corrupted=True,
                )
            return DbVaultState(
                exists=True,
                schema_present=True,
                recovery_acknowledged=ack is not None,
                self_test=self_test,
                has_documents=has_documents,
                corrupted=False,
            )
    except VaultCorruptionError, sqlite3.Error, OSError:
        return DbVaultState(
            exists=True,
            schema_present=False,
            recovery_acknowledged=False,
            self_test=None,
            has_documents=False,
            corrupted=True,
        )


class DocumentStore:
    """SQLite-backed encrypted document vault with explicit key-adapter seam."""

    def __init__(
        self,
        *,
        key_adapter: KeyAdapter | None = None,
        db_path: Path | None = None,
    ) -> None:
        self._key_adapter: KeyAdapter = (
            key_adapter if key_adapter is not None else default_key_adapter()
        )
        self._db_path: Path | None = db_path
        self._key_status: KeyStatus = "key_missing"
        self._cipher: VaultCipher | None = None

    def _connect(self) -> sqlite3.Connection:
        if self._db_path is None:
            return connect(SERVICE_NAME)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self._db_path, timeout=BUSY_TIMEOUT)
        try:
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise sqlite3.OperationalError("could not enable WAL mode")
            db.execute("PRAGMA foreign_keys = ON")
            if db.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise sqlite3.OperationalError("could not enable foreign keys")
            db.row_factory = sqlite3.Row
        except BaseException:
            db.close()
            raise
        return db

    def _resolved_db_path(self) -> Path:
        if self._db_path is not None:
            return self._db_path
        return data_dir() / SERVICE_NAME / f"{SERVICE_NAME}.db"

    def _worker_lock_path(self) -> Path:
        db_path = self._resolved_db_path()
        return db_path.with_name(f"{db_path.name}.worker.lock")

    @contextmanager
    def try_worker_lease(self) -> Iterator[bool]:
        """Try to acquire the DB-scoped exclusive nonblocking cross-process worker lease.

        Yields True while this caller owns the OS flock on the private mode-0600
        empty lock file beside `documents.db`, or False when another live worker
        or recovery operation already holds it. Always unlocks and closes the
        descriptor on normal exit or any exception; OS process death releases
        the lease immediately.
        """
        lock_path = self._worker_lock_path()
        lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = (
            os.O_RDWR
            | os.O_CREAT
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        fd = os.open(lock_path, flags, 0o600)
        locked = False
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                fd = -1
                yield False
                return
            locked = True
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError("worker lock path is not a regular file")
            if (st.st_mode & 0o777) != 0o600:
                os.fchmod(fd, 0o600)
            yield True
        finally:
            if fd >= 0:
                try:
                    if locked:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)

    def _tighten_permissions(self) -> None:
        path = self._resolved_db_path()
        try:
            os.chmod(path.parent, 0o700)
            if path.exists():
                os.chmod(path, 0o600)
        except OSError:
            pass

    def reload_key(self) -> KeyStatus:
        """Load the master key from the configured adapter into process memory only."""
        loaded = self._key_adapter.load_master_key()
        self._key_status = loaded.status
        if loaded.status == "ok" and loaded.master_key is not None:
            self._cipher = VaultCipher(loaded.master_key)
        else:
            self._cipher = None
        return self._key_status

    def initialize(self) -> None:
        """Create schema idempotently, migrate additive tables, tighten permissions, and load key state."""
        with closing(self._connect()) as db, transaction(db, write=True):
            for stmt in _SCHEMA_STATEMENTS:
                db.execute(stmt)
            _migrate_reminder_receipts(db)
            db.execute(
                "INSERT OR IGNORE INTO vault_state (singleton, schema_version) "
                "VALUES (1, ?)",
                (SCHEMA_VERSION,),
            )
        self._tighten_permissions()
        self.reload_key()

    def recovery_acknowledged(self) -> bool:
        with closing(self._connect()) as db:
            ack, _ = _read_vault_state(db)
            return ack is not None

    def readiness(self) -> Readiness:
        """Return fixed readiness enum; never reveals counts, ids, or key details."""
        if self._key_status in UNAVAILABLE_KEY_STATUSES:
            return "key_unavailable"
        try:
            with closing(self._connect()) as db:
                ack, self_test = _read_vault_state(db)
        except VaultCorruptionError, sqlite3.Error:
            return "key_unavailable"
        if ack is None:
            return "setup_required"
        if self._cipher is None or self._key_status != "ok" or self_test is None:
            return "key_unavailable"
        try:
            self._cipher.verify_self_test(self_test)
        except VaultCorruptionError:
            return "key_unavailable"
        return "ready"

    def health(self) -> dict[str, str]:
        """Fixed liveness and readiness payload for `/documents/healthz`."""
        return {"status": "ok", "readiness": self.readiness()}

    def acknowledge_recovery(self) -> str:
        """Record recovery-copy acknowledgement bound to the active master key."""
        if self._cipher is None or self._key_status != "ok":
            raise VaultNotReadyError("key_unavailable")
        with closing(self._connect()) as db, transaction(db, write=True):
            ack, existing_self_test = _read_vault_state(db)
            if ack is not None:
                if existing_self_test is None:
                    raise VaultCorruptionError()
                self._cipher.verify_self_test(existing_self_test)
                return ack
            if db.execute("SELECT 1 FROM documents LIMIT 1").fetchone() is not None:
                raise VaultCorruptionError()
            now = _utc_now()
            self_test = self._cipher.seal_self_test()
            self._cipher.verify_self_test(self_test)
            cursor = db.execute(
                "UPDATE vault_state "
                "SET recovery_acknowledged_at = ?, self_test_nonce = ?, self_test_ciphertext = ? "
                "WHERE singleton = 1",
                (now, self_test.nonce, self_test.ciphertext),
            )
            if cursor.rowcount != 1:
                raise VaultCorruptionError()
            persisted_ack, persisted_blob = _read_vault_state(db)
            if persisted_ack != now or persisted_blob is None:
                raise VaultCorruptionError()
            self._cipher.verify_self_test(persisted_blob)
            return now

    def verify_self_test(self) -> bool:
        """Verify the stored decrypt self-test record against the loaded master key."""
        if self._cipher is None or self._key_status != "ok":
            raise VaultNotReadyError("key_unavailable")
        with closing(self._connect()) as db:
            ack, self_test = _read_vault_state(db)
        if ack is None or self_test is None:
            raise VaultNotReadyError("setup_required")
        self._cipher.verify_self_test(self_test)
        return True

    def _require_ready_cipher(self, db: sqlite3.Connection) -> VaultCipher:
        if self._key_status in UNAVAILABLE_KEY_STATUSES:
            raise VaultNotReadyError("key_unavailable")
        ack, self_test = _read_vault_state(db)
        if ack is None:
            raise VaultNotReadyError("setup_required")
        if self._cipher is None or self._key_status != "ok" or self_test is None:
            raise VaultNotReadyError("key_unavailable")
        try:
            self._cipher.verify_self_test(self_test)
        except VaultCorruptionError:
            raise VaultNotReadyError("key_unavailable") from None
        return self._cipher

    def _require_loaded_cipher(self, db: sqlite3.Connection) -> VaultCipher:
        if self._key_status in UNAVAILABLE_KEY_STATUSES:
            raise VaultNotReadyError("key_unavailable")
        if self._cipher is None or self._key_status != "ok":
            ack, _ = _read_vault_state(db)
            raise VaultNotReadyError(
                "setup_required" if ack is None else "key_unavailable"
            )
        return self._cipher

    def ingest(
        self,
        body: bytes | bytearray | memoryview | BinaryIO,
        *,
        mime: str,
        source_kind: SourceKind,
        source_ref: str | None = None,
        metadata: dict[str, Any] | None = None,
        text: str | None = None,
    ) -> IngestReceipt:
        """Encrypt and atomically commit a document with its pending processing job.

        Fails closed before reading a single byte of `body` if the vault key is
        unavailable or recovery acknowledgement has not been recorded.
        """
        with closing(self._connect()) as db:
            cipher = self._require_ready_cipher(db)
            validated_source = _validate_source_kind(source_kind)
            validated_mime = _validate_mime(mime)
            validated_ref = _validate_source_ref(source_ref)
            meta_dict: dict[str, Any] = {} if metadata is None else metadata
            encode_metadata(meta_dict)
            if text is not None:
                encode_text(text)

            source_digest = (
                cipher.source_digest(validated_source, validated_ref)
                if validated_ref is not None
                else None
            )

            original_bytes = _read_body(body)

            if source_digest is not None:
                existing = db.execute(
                    "SELECT id, state, version FROM documents "
                    "WHERE source_kind = ? AND source_digest = ?",
                    (validated_source, source_digest),
                ).fetchone()
                if existing is not None:
                    return IngestReceipt(
                        id=existing["id"],
                        state=existing["state"],
                        version=existing["version"],
                        created=False,
                    )

            doc_id = _new_doc_id()
            sealed = cipher.seal_document(
                doc_id=doc_id,
                version=1,
                original=original_bytes,
                metadata=meta_dict,
                text=text,
            )
            now = _utc_now()
            with transaction(db, write=True):
                if source_digest is not None:
                    existing = db.execute(
                        "SELECT id, state, version FROM documents "
                        "WHERE source_kind = ? AND source_digest = ?",
                        (validated_source, source_digest),
                    ).fetchone()
                    if existing is not None:
                        return IngestReceipt(
                            id=existing["id"],
                            state=existing["state"],
                            version=existing["version"],
                            created=False,
                        )
                db.execute(
                    """
                    INSERT INTO documents (
                        id, state, review_state, created_at, updated_at, deleted_at,
                        version, source_kind, source_digest, mime, ciphertext_size,
                        wrapped_dek, wrap_nonce, original_nonce, original_ciphertext,
                        metadata_nonce, metadata_ciphertext, text_nonce, text_ciphertext,
                        last_error_code
                    ) VALUES (
                        ?, 'processing', 'none', ?, ?, NULL,
                        1, ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        NULL
                    )
                    """,
                    (
                        doc_id,
                        now,
                        now,
                        validated_source,
                        source_digest,
                        validated_mime,
                        len(sealed.original.ciphertext),
                        sealed.wrapped_dek.ciphertext,
                        sealed.wrapped_dek.nonce,
                        sealed.original.nonce,
                        sealed.original.ciphertext,
                        sealed.metadata.nonce,
                        sealed.metadata.ciphertext,
                        sealed.text.nonce if sealed.text is not None else None,
                        sealed.text.ciphertext if sealed.text is not None else None,
                    ),
                )
                db.execute(
                    """
                    INSERT INTO document_jobs (
                        document_id, state, attempts, started_at, created_at, updated_at
                    ) VALUES (?, 'pending', 0, NULL, ?, ?)
                    """,
                    (doc_id, now, now),
                )
            _LOG.info(
                "documents: ingested state=processing ciphertext_bytes=%d",
                len(sealed.original.ciphertext),
            )
            return IngestReceipt(id=doc_id, state="processing", version=1, created=True)

    def _fetch_document_row(self, db: sqlite3.Connection, doc_id: str) -> sqlite3.Row:
        if type(doc_id) is not str or not _DOC_ID_RE.fullmatch(doc_id):
            raise DocumentNotFoundError()
        row = db.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
        if row is None:
            raise DocumentNotFoundError()
        return row

    def get_summary(self, doc_id: str) -> DocumentSummary | None:
        if type(doc_id) is not str or not _DOC_ID_RE.fullmatch(doc_id):
            return None
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT id, state, review_state, version, source_kind, mime, "
                "ciphertext_size, created_at, updated_at, deleted_at, last_error_code "
                "FROM documents WHERE id = ?",
                (doc_id,),
            ).fetchone()
            return _row_summary(row) if row is not None else None

    def get_job(self, doc_id: str) -> JobRecord | None:
        if type(doc_id) is not str or not _DOC_ID_RE.fullmatch(doc_id):
            return None
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT document_id, state, attempts, started_at, created_at, updated_at "
                "FROM document_jobs WHERE document_id = ?",
                (doc_id,),
            ).fetchone()
            return _row_job(row) if row is not None else None

    def _fetch_job_row(self, db: sqlite3.Connection, doc_id: str) -> sqlite3.Row:
        row = db.execute(
            "SELECT document_id, state, attempts, started_at, created_at, updated_at "
            "FROM document_jobs WHERE document_id = ?",
            (doc_id,),
        ).fetchone()
        if row is None:
            raise JobConflictError()
        return row

    def _fetch_claimed_pair(
        self,
        db: sqlite3.Connection,
        doc_id: str,
        *,
        expected_version: int,
        expected_attempts: int,
    ) -> tuple[sqlite3.Row, sqlite3.Row]:
        doc_row = self._fetch_document_row(db, doc_id)
        if doc_row["version"] != expected_version:
            raise VersionConflictError()
        job_row = self._fetch_job_row(db, doc_id)
        if job_row["state"] != "running" or job_row["attempts"] != expected_attempts:
            raise JobConflictError()
        return doc_row, job_row

    def claim_next_job(self) -> ClaimedJob | None:
        """Atomically claim the oldest pending job under BEGIN IMMEDIATE.

        Enforces one active running job at a time and the fixed `MAX_JOB_ATTEMPTS`
        policy: returns None when another job is already running or no eligible
        pending job exists.
        """
        with closing(self._connect()) as db:
            self._require_ready_cipher(db)
            with transaction(db, write=True):
                active = db.execute(
                    "SELECT 1 FROM document_jobs WHERE state = 'running' LIMIT 1"
                ).fetchone()
                if active is not None:
                    return None
                row = db.execute(
                    """
                    SELECT j.document_id, j.attempts, j.created_at, d.version, d.mime
                    FROM document_jobs AS j
                    JOIN documents AS d ON d.id = j.document_id
                    WHERE j.state = 'pending'
                      AND j.attempts < ?
                      AND d.deleted_at IS NULL
                    ORDER BY j.created_at ASC, j.rowid ASC, j.document_id ASC
                    LIMIT 1
                    """,
                    (MAX_JOB_ATTEMPTS,),
                ).fetchone()
                if row is None:
                    return None
                now = _utc_now()
                next_attempts = row["attempts"] + 1
                cursor = db.execute(
                    """
                    UPDATE document_jobs
                    SET state = 'running', attempts = ?, started_at = ?, updated_at = ?
                    WHERE document_id = ? AND state = 'pending' AND attempts = ?
                    """,
                    (
                        next_attempts,
                        now,
                        now,
                        row["document_id"],
                        row["attempts"],
                    ),
                )
                if cursor.rowcount != 1:
                    raise JobConflictError()
                claimed = ClaimedJob(
                    document_id=row["document_id"],
                    document_version=row["version"],
                    mime=row["mime"],
                    attempts=next_attempts,
                    started_at=now,
                    created_at=row["created_at"],
                    updated_at=now,
                )
        _LOG.info(
            "documents: job_claimed doc_id=%s attempt=%d",
            claimed.document_id,
            claimed.attempts,
        )
        return claimed

    def _recover_running_jobs_leased(self) -> tuple[RecoveredJob, ...]:
        recovered: list[RecoveredJob] = []
        with closing(self._connect()) as db, transaction(db, write=True):
            rows = db.execute(
                """
                SELECT j.document_id, j.attempts
                FROM document_jobs AS j
                JOIN documents AS d ON d.id = j.document_id
                WHERE j.state = 'running'
                ORDER BY j.created_at ASC, j.rowid ASC, j.document_id ASC
                """
            ).fetchall()
            if not rows:
                return ()
            now = _utc_now()
            for row in rows:
                doc_id = row["document_id"]
                attempts = row["attempts"]
                will_retry = attempts < MAX_JOB_ATTEMPTS
                next_job_state, next_doc_state, next_review_state = (
                    _failure_target_states(will_retry)
                )
                doc_cursor = db.execute(
                    """
                    UPDATE documents
                    SET state = ?, review_state = ?, last_error_code = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        next_doc_state,
                        next_review_state,
                        RECOVERY_ERROR_CODE,
                        now,
                        doc_id,
                    ),
                )
                if doc_cursor.rowcount != 1:
                    raise DocumentNotFoundError()
                job_cursor = db.execute(
                    """
                    UPDATE document_jobs
                    SET state = ?, started_at = NULL, updated_at = ?
                    WHERE document_id = ? AND state = 'running' AND attempts = ?
                    """,
                    (next_job_state, now, doc_id, attempts),
                )
                if job_cursor.rowcount != 1:
                    raise JobConflictError()
                recovered.append(
                    RecoveredJob(
                        document_id=doc_id,
                        job_state=next_job_state,
                        document_state=next_doc_state,
                        review_state=next_review_state,
                        attempts=attempts,
                        error_code=RECOVERY_ERROR_CODE,
                    )
                )
        for item in recovered:
            _LOG.warning(
                "documents: job_recovered doc_id=%s job_state=%s document_state=%s "
                "attempts=%d error_code=%s",
                item.document_id,
                item.job_state,
                item.document_state,
                item.attempts,
                item.error_code,
            )
        return tuple(recovered)

    def try_recover_running_jobs(self) -> tuple[RecoveredJob, ...] | None:
        """Atomically repair orphaned running jobs when the worker lease is free.

        Returns `None` without mutating the database if a live worker or recovery
        operation currently holds the DB-scoped cross-process worker lease.
        Otherwise repairs every `running` job: jobs below `MAX_JOB_ATTEMPTS`
        return to `pending` (`documents.state='processing'`); jobs at or above
        `MAX_JOB_ATTEMPTS` transition to terminal `failed`
        (`documents.state='failed'`, `review_state='pending'`). Records only the
        fixed content-free code `worker_interrupted`.
        """
        with self.try_worker_lease() as acquired:
            if not acquired:
                return None
            return self._recover_running_jobs_leased()

    def recover_running_jobs(self) -> tuple[RecoveredJob, ...]:
        """Atomically repair orphaned running jobs when no live worker owns the lease.

        Acquires the DB-scoped exclusive nonblocking cross-process worker lease
        shared with `DocumentProcessor.run_one()`. Returns `()` without mutating
        the database if a live worker or recovery operation currently holds the
        lease.
        """
        recovered = self.try_recover_running_jobs()
        return () if recovered is None else recovered

    def complete_job(
        self,
        doc_id: str,
        *,
        expected_version: int,
        expected_attempts: int,
        metadata: dict[str, Any],
        text: str,
        state: DocumentState,
        review_state: ReviewState,
    ) -> JobFinishResult:
        """Atomically CAS-update encrypted text+metadata, document state/version, and job=done."""
        if type(expected_version) is not int or expected_version < 1:
            raise VersionConflictError()
        if type(expected_attempts) is not int or expected_attempts < 1:
            raise JobConflictError()
        validated_state, validated_review = _validate_completion_states(
            state, review_state
        )
        encode_metadata(metadata)
        encode_text(text)

        with closing(self._connect()) as db:
            cipher = self._require_ready_cipher(db)
            with transaction(db, write=True):
                row, _job_row = self._fetch_claimed_pair(
                    db,
                    doc_id,
                    expected_version=expected_version,
                    expected_attempts=expected_attempts,
                )
                if row["deleted_at"] is not None:
                    raise DocumentStateError("document_trashed")
                original, _cur_meta, _cur_text = cipher.open_document(
                    _row_sealed(row), doc_id=row["id"], version=row["version"]
                )
                final_metadata = reconcile_completed_metadata(_cur_meta, metadata)
                next_version = expected_version + 1
                resealed = cipher.seal_document(
                    doc_id=doc_id,
                    version=next_version,
                    original=original,
                    metadata=final_metadata,
                    text=text,
                )
                assert resealed.text is not None
                now = _utc_now()
                doc_cursor = db.execute(
                    """
                    UPDATE documents
                    SET state = ?, review_state = ?, updated_at = ?, version = ?,
                        ciphertext_size = ?, wrapped_dek = ?, wrap_nonce = ?,
                        original_nonce = ?, original_ciphertext = ?,
                        metadata_nonce = ?, metadata_ciphertext = ?,
                        text_nonce = ?, text_ciphertext = ?,
                        last_error_code = NULL
                    WHERE id = ? AND version = ?
                    """,
                    (
                        validated_state,
                        validated_review,
                        now,
                        next_version,
                        len(resealed.original.ciphertext),
                        resealed.wrapped_dek.ciphertext,
                        resealed.wrapped_dek.nonce,
                        resealed.original.nonce,
                        resealed.original.ciphertext,
                        resealed.metadata.nonce,
                        resealed.metadata.ciphertext,
                        resealed.text.nonce,
                        resealed.text.ciphertext,
                        doc_id,
                        expected_version,
                    ),
                )
                if doc_cursor.rowcount != 1:
                    raise VersionConflictError()
                job_cursor = db.execute(
                    """
                    UPDATE document_jobs
                    SET state = 'done', started_at = NULL, updated_at = ?
                    WHERE document_id = ? AND state = 'running' AND attempts = ?
                    """,
                    (now, doc_id, expected_attempts),
                )
                if job_cursor.rowcount != 1:
                    raise JobConflictError()
                _replace_document_terms(db, cipher, doc_id, final_metadata, text)
                return JobFinishResult(
                    document=_row_summary(self._fetch_document_row(db, doc_id)),
                    job=_row_job(self._fetch_job_row(db, doc_id)),
                )

    def fail_job(
        self,
        doc_id: str,
        *,
        expected_version: int,
        expected_attempts: int,
        error_code: str,
    ) -> JobFinishResult:
        """Atomically publish a retryable requeue or terminal failure for a running job.

        Retryability and the fixed `MAX_JOB_ATTEMPTS = 3` cap are derived solely
        from `error_code` and the job's current attempt count.
        """
        if type(expected_version) is not int or expected_version < 1:
            raise VersionConflictError()
        if type(expected_attempts) is not int or expected_attempts < 1:
            raise JobConflictError()
        validated_error = _validate_processing_error_code(error_code)

        with closing(self._connect()) as db, transaction(db, write=True):
            _doc_row, job_row = self._fetch_claimed_pair(
                db,
                doc_id,
                expected_version=expected_version,
                expected_attempts=expected_attempts,
            )
            will_retry = (
                is_retryable_error_code(validated_error)
                and job_row["attempts"] < MAX_JOB_ATTEMPTS
            )
            next_job_state, next_doc_state, next_review_state = _failure_target_states(
                will_retry
            )
            now = _utc_now()
            doc_cursor = db.execute(
                """
                UPDATE documents
                SET state = ?, review_state = ?, last_error_code = ?, updated_at = ?
                WHERE id = ? AND version = ?
                """,
                (
                    next_doc_state,
                    next_review_state,
                    validated_error,
                    now,
                    doc_id,
                    expected_version,
                ),
            )
            if doc_cursor.rowcount != 1:
                raise VersionConflictError()
            job_cursor = db.execute(
                """
                UPDATE document_jobs
                SET state = ?, started_at = NULL, updated_at = ?
                WHERE document_id = ? AND state = 'running' AND attempts = ?
                """,
                (next_job_state, now, doc_id, expected_attempts),
            )
            if job_cursor.rowcount != 1:
                raise JobConflictError()
            result = JobFinishResult(
                document=_row_summary(self._fetch_document_row(db, doc_id)),
                job=_row_job(self._fetch_job_row(db, doc_id)),
            )

        _LOG.warning(
            "documents: job_failed doc_id=%s error_code=%s job_state=%s "
            "document_state=%s attempts=%d",
            result.document.id,
            validated_error,
            result.job.state,
            result.document.state,
            result.job.attempts,
        )
        return result

    def _release_claimed_job(
        self,
        doc_id: str,
        *,
        expected_attempts: int,
        reason: Literal["conflict", "cancelled"],
    ) -> JobRecord:
        if type(doc_id) is not str or not _DOC_ID_RE.fullmatch(doc_id):
            raise JobConflictError()
        if type(expected_attempts) is not int or expected_attempts < 0:
            raise JobConflictError()

        with closing(self._connect()) as db, transaction(db, write=True):
            job_row = self._fetch_job_row(db, doc_id)
            if (
                job_row["state"] != "running"
                or job_row["attempts"] != expected_attempts
            ):
                raise JobConflictError()
            next_attempts = max(expected_attempts - 1, 0)
            now = _utc_now()
            job_cursor = db.execute(
                """
                UPDATE document_jobs
                SET state = 'pending', attempts = ?, started_at = NULL, updated_at = ?
                WHERE document_id = ? AND state = 'running' AND attempts = ?
                """,
                (next_attempts, now, doc_id, expected_attempts),
            )
            if job_cursor.rowcount != 1:
                raise JobConflictError()
            released = _row_job(self._fetch_job_row(db, doc_id))

        _LOG.info(
            "documents: job_released doc_id=%s reason=%s job_state=%s attempts=%d",
            released.document_id,
            reason,
            released.state,
            released.attempts,
        )
        return released

    def release_job_on_conflict(
        self,
        doc_id: str,
        *,
        expected_attempts: int,
    ) -> JobRecord:
        """Atomically release a claimed running job after a version/publish conflict.

        Requeues `document_jobs` to `pending`, clears `started_at`, and decrements
        `attempts` by 1 (bounded at 0) under `BEGIN IMMEDIATE` CAS on
        `(state='running', attempts=expected_attempts)`. Never modifies
        `documents`, preserving concurrent operator updates verbatim. Raises
        `JobConflictError` if the job row no longer matches the expected claim.
        """
        return self._release_claimed_job(
            doc_id,
            expected_attempts=expected_attempts,
            reason="conflict",
        )

    def release_job_on_cancel(
        self,
        doc_id: str,
        *,
        expected_attempts: int,
    ) -> JobRecord:
        """Atomically release a claimed running job on operational cancellation.

        Requeues `document_jobs` to `pending`, clears `started_at`, and decrements
        `attempts` by 1 (bounded at 0) under `BEGIN IMMEDIATE` CAS without
        touching `documents` or recording any failure code.
        """
        return self._release_claimed_job(
            doc_id,
            expected_attempts=expected_attempts,
            reason="cancelled",
        )

    def open_document(self, doc_id: str) -> DocumentRecord:
        """Decrypt all fields of a document atomically; fail closed on any tampering."""
        with closing(self._connect()) as db:
            cipher = self._require_loaded_cipher(db)
            row = self._fetch_document_row(db, doc_id)
        sealed = _row_sealed(row)
        try:
            original, metadata, text = cipher.open_document(
                sealed, doc_id=row["id"], version=row["version"]
            )
        except VaultCorruptionError:
            _LOG.error("documents: vault_corrupted")
            raise
        return DocumentRecord(
            summary=_row_summary(row),
            original=original,
            metadata=metadata,
            text=text,
        )

    def open_original(self, doc_id: str) -> bytes:
        with closing(self._connect()) as db:
            cipher = self._require_loaded_cipher(db)
            row = self._fetch_document_row(db, doc_id)
        sealed = _row_sealed(row)
        try:
            dek = cipher.unwrap_key(
                sealed.wrapped_dek, doc_id=row["id"], version=row["version"]
            )
            return cipher.open_field(
                dek,
                sealed.original,
                doc_id=row["id"],
                field="original",
                version=row["version"],
            )
        except VaultCorruptionError:
            _LOG.error("documents: vault_corrupted")
            raise

    def open_metadata(self, doc_id: str) -> dict[str, Any]:
        with closing(self._connect()) as db:
            cipher = self._require_loaded_cipher(db)
            row = self._fetch_document_row(db, doc_id)
        sealed = _row_sealed(row)
        try:
            dek = cipher.unwrap_key(
                sealed.wrapped_dek, doc_id=row["id"], version=row["version"]
            )
            raw = cipher.open_field(
                dek,
                sealed.metadata,
                doc_id=row["id"],
                field="metadata",
                version=row["version"],
            )
            return decode_metadata(raw)
        except VaultCorruptionError:
            _LOG.error("documents: vault_corrupted")
            raise

    def open_text(self, doc_id: str) -> str | None:
        with closing(self._connect()) as db:
            cipher = self._require_loaded_cipher(db)
            row = self._fetch_document_row(db, doc_id)
        sealed = _row_sealed(row)
        if sealed.text is None:
            return None
        try:
            dek = cipher.unwrap_key(
                sealed.wrapped_dek, doc_id=row["id"], version=row["version"]
            )
            raw = cipher.open_field(
                dek,
                sealed.text,
                doc_id=row["id"],
                field="text",
                version=row["version"],
            )
            return decode_text(raw)
        except VaultCorruptionError:
            _LOG.error("documents: vault_corrupted")
            raise

    def update_content(
        self,
        doc_id: str,
        *,
        expected_version: int,
        metadata: dict[str, Any] | object = _UNSET,
        text: str | None | object = _UNSET,
        state: DocumentState | None = None,
        review_state: ReviewState | None = None,
        last_error_code: str | None | object = _UNSET,
    ) -> DocumentSummary:
        """Compare-and-set versioned update re-sealing fields under a fresh DEK."""
        update = _normalize_content_update(
            expected_version=expected_version,
            metadata=metadata,
            text=text,
            state=state,
            review_state=review_state,
            last_error_code=last_error_code,
        )

        with closing(self._connect()) as db:
            cipher = self._require_ready_cipher(db)
            with transaction(db, write=True):
                row = self._fetch_document_row(db, doc_id)
                if row["version"] != expected_version:
                    raise VersionConflictError()
                original, current_meta, current_text = cipher.open_document(
                    _row_sealed(row), doc_id=row["id"], version=row["version"]
                )
                next_version = expected_version + 1
                next_meta, next_text, next_state, next_review, next_error = (
                    update.resolve(row, current_meta, current_text)
                )
                resealed = cipher.seal_document(
                    doc_id=doc_id,
                    version=next_version,
                    original=original,
                    metadata=next_meta,
                    text=next_text,
                )
                text_nonce, text_ciphertext = (
                    (resealed.text.nonce, resealed.text.ciphertext)
                    if resealed.text is not None
                    else (None, None)
                )
                cursor = db.execute(
                    """
                    UPDATE documents
                    SET state = ?, review_state = ?, updated_at = ?, version = ?,
                        ciphertext_size = ?, wrapped_dek = ?, wrap_nonce = ?,
                        original_nonce = ?, original_ciphertext = ?,
                        metadata_nonce = ?, metadata_ciphertext = ?,
                        text_nonce = ?, text_ciphertext = ?,
                        last_error_code = ?
                    WHERE id = ? AND version = ?
                    """,
                    (
                        next_state,
                        next_review,
                        _utc_now(),
                        next_version,
                        len(resealed.original.ciphertext),
                        resealed.wrapped_dek.ciphertext,
                        resealed.wrapped_dek.nonce,
                        resealed.original.nonce,
                        resealed.original.ciphertext,
                        resealed.metadata.nonce,
                        resealed.metadata.ciphertext,
                        text_nonce,
                        text_ciphertext,
                        next_error,
                        doc_id,
                        expected_version,
                    ),
                )
                if cursor.rowcount != 1:
                    raise VersionConflictError()
                return _row_summary(self._fetch_document_row(db, doc_id))

    def _fetch_meta_row(self, db: sqlite3.Connection, doc_id: str) -> sqlite3.Row:
        if type(doc_id) is not str or not _DOC_ID_RE.fullmatch(doc_id):
            raise DocumentNotFoundError()
        row = db.execute(
            f"SELECT {_META_SELECT_COLUMNS} FROM documents AS d WHERE d.id = ?",
            (doc_id,),
        ).fetchone()
        if row is None:
            raise DocumentNotFoundError()
        return row

    def _fetch_optional_job_row(
        self, db: sqlite3.Connection, doc_id: str
    ) -> sqlite3.Row | None:
        return db.execute(
            "SELECT document_id, state, attempts, started_at, created_at, updated_at "
            "FROM document_jobs WHERE document_id = ?",
            (doc_id,),
        ).fetchone()

    def _reseal_and_update_row(
        self,
        db: sqlite3.Connection,
        cipher: VaultCipher,
        row: sqlite3.Row,
        *,
        original: bytes,
        metadata: dict[str, Any],
        text: str | None,
        state: str,
        review_state: str,
        last_error_code: str | None,
        deleted_at: str | None,
        now: str,
    ) -> int:
        doc_id = row["id"]
        expected_version = row["version"]
        next_version = expected_version + 1
        resealed = cipher.seal_document(
            doc_id=doc_id,
            version=next_version,
            original=original,
            metadata=metadata,
            text=text,
        )
        text_nonce, text_ciphertext = (
            (resealed.text.nonce, resealed.text.ciphertext)
            if resealed.text is not None
            else (None, None)
        )
        cursor = db.execute(
            """
            UPDATE documents
            SET state = ?, review_state = ?, updated_at = ?, deleted_at = ?,
                version = ?, ciphertext_size = ?, wrapped_dek = ?, wrap_nonce = ?,
                original_nonce = ?, original_ciphertext = ?,
                metadata_nonce = ?, metadata_ciphertext = ?,
                text_nonce = ?, text_ciphertext = ?, last_error_code = ?
            WHERE id = ? AND version = ?
            """,
            (
                state,
                review_state,
                now,
                deleted_at,
                next_version,
                len(resealed.original.ciphertext),
                resealed.wrapped_dek.ciphertext,
                resealed.wrapped_dek.nonce,
                resealed.original.nonce,
                resealed.original.ciphertext,
                resealed.metadata.nonce,
                resealed.metadata.ciphertext,
                text_nonce,
                text_ciphertext,
                last_error_code,
                doc_id,
                expected_version,
            ),
        )
        if cursor.rowcount != 1:
            raise VersionConflictError()
        return next_version

    def _fetch_list_batch(
        self,
        db: sqlite3.Connection,
        base_clauses: list[str],
        base_params: list[Any],
        keyset: tuple[str, str] | None,
    ) -> list[sqlite3.Row]:
        clauses = list(base_clauses)
        params = list(base_params)
        if keyset is not None:
            clauses.append("(d.updated_at < ? OR (d.updated_at = ? AND d.id > ?))")
            params.extend((keyset[0], keyset[0], keyset[1]))
        where_sql = " AND ".join(clauses)
        return db.execute(
            f"SELECT {_META_SELECT_COLUMNS} FROM documents AS d "
            f"WHERE {where_sql} "
            "ORDER BY d.updated_at DESC, d.id ASC LIMIT ?",
            (*params, _LIST_DECRYPT_BATCH),
        ).fetchall()

    def _scan_list_batch(
        self,
        cipher: VaultCipher,
        rows: list[sqlite3.Row],
        *,
        query: DocumentQuery,
        reference_date: date,
        matches: list[DocumentListItem],
        scanned: int,
    ) -> tuple[int, int, tuple[str, str] | None]:
        processed = 0
        keyset: tuple[str, str] | None = None
        for row in rows:
            scanned += 1
            processed += 1
            keyset = (row["updated_at"], row["id"])
            raw_meta, _ = _open_row_metadata_and_text(cipher, row, include_text=False)
            parsed = DocumentMetadata.from_stored(raw_meta)
            if matches_post_decrypt_filters(
                state=row["state"],
                review_state=row["review_state"],
                metadata=parsed,
                query=query,
                reference_date=reference_date,
            ):
                matches.append(_build_list_item(row, parsed))
                if len(matches) > query.limit:
                    break
            if scanned >= _MAX_LIST_SCAN_ROWS:
                break
        return scanned, processed, keyset

    def _list_without_text_query(
        self,
        db: sqlite3.Connection,
        cipher: VaultCipher,
        query: DocumentQuery,
        *,
        reference_date: date,
    ) -> DocumentListPage:
        keyset = decode_list_cursor(query.cursor) if query.cursor is not None else None
        base_clauses, base_params = _build_operational_sql_clauses(query)
        matches: list[DocumentListItem] = []
        scanned = 0
        exhausted = False

        while scanned < _MAX_LIST_SCAN_ROWS and len(matches) <= query.limit:
            rows = self._fetch_list_batch(db, base_clauses, base_params, keyset)
            if not rows:
                exhausted = True
                break
            scanned, processed, keyset = self._scan_list_batch(
                cipher,
                rows,
                query=query,
                reference_date=reference_date,
                matches=matches,
                scanned=scanned,
            )
            if processed == len(rows) and len(rows) < _LIST_DECRYPT_BATCH:
                exhausted = True
                break

        return _finalize_list_page(
            matches, limit=query.limit, exhausted=exhausted, keyset=keyset
        )

    def _fetch_search_candidates(
        self,
        db: sqlite3.Connection,
        digests: tuple[bytes, ...],
        query: DocumentQuery,
    ) -> list[sqlite3.Row]:
        clauses, params = _build_operational_sql_clauses(query)
        placeholders = ", ".join("?" for _ in digests)
        where_sql = " AND ".join(clauses)
        return db.execute(
            f"""
            SELECT {_META_SELECT_COLUMNS}
            FROM documents AS d
            JOIN (
                SELECT document_id
                FROM document_terms
                WHERE term_digest IN ({placeholders})
                GROUP BY document_id
                HAVING COUNT(*) = ?
            ) AS m ON m.document_id = d.id
            WHERE {where_sql}
            ORDER BY d.updated_at DESC, d.id ASC
            LIMIT ?
            """,
            (*digests, len(digests), *params, MAX_SEARCH_CANDIDATES + 1),
        ).fetchall()

    def _search_with_text_query(
        self,
        db: sqlite3.Connection,
        cipher: VaultCipher,
        query: DocumentQuery,
        *,
        reference_date: date,
    ) -> DocumentListPage:
        assert query.q is not None
        ordered_terms, unique_terms = parse_search_query(query.q)
        offset = decode_search_cursor(query.cursor) if query.cursor is not None else 0
        if not unique_terms:
            return DocumentListPage(
                items=(),
                limit=query.limit,
                has_more=False,
                next_cursor=None,
                candidates_truncated=False,
            )

        digests = compute_blind_digests(cipher, unique_terms)
        rows = self._fetch_search_candidates(db, digests, query)
        candidates_truncated = len(rows) > MAX_SEARCH_CANDIDATES
        rows = rows[:MAX_SEARCH_CANDIDATES]

        ranked: list[tuple[tuple[int, int, int, int], str, str, DocumentListItem]] = []
        for row in rows:
            raw_meta, text = _open_row_metadata_and_text(cipher, row, include_text=True)
            parsed = DocumentMetadata.from_stored(raw_meta)
            if not matches_post_decrypt_filters(
                state=row["state"],
                review_state=row["review_state"],
                metadata=parsed,
                query=query,
                reference_date=reference_date,
            ):
                continue
            match = evaluate_search_candidate(
                ordered_query=ordered_terms,
                unique_query=unique_terms,
                metadata=raw_meta,
                text=text,
            )
            if match is None:
                continue
            ranked.append(
                (
                    match.rank_key,
                    row["updated_at"],
                    row["id"],
                    _build_list_item(row, parsed, snippet=match.snippet),
                )
            )

        ranked.sort(key=lambda entry: entry[2])
        ranked.sort(key=lambda entry: entry[1], reverse=True)
        ranked.sort(key=lambda entry: entry[0], reverse=True)

        page_slice = ranked[offset : offset + query.limit]
        next_offset = offset + query.limit
        has_more = next_offset < len(ranked)
        return DocumentListPage(
            items=tuple(entry[3] for entry in page_slice),
            limit=query.limit,
            has_more=has_more,
            next_cursor=encode_search_cursor(next_offset) if has_more else None,
            candidates_truncated=candidates_truncated,
        )

    def list_documents(
        self,
        query: DocumentQuery | Mapping[str, Any] | None = None,
        *,
        reference_date: date | None = None,
    ) -> DocumentListPage:
        """List or search documents over encrypted metadata and HMAC blind terms."""
        with closing(self._connect()) as db:
            cipher = self._require_ready_cipher(db)
            ref_date = _validate_reference_date(reference_date)
            parsed_query = coerce_query(query)
            if parsed_query.q is None:
                return self._list_without_text_query(
                    db, cipher, parsed_query, reference_date=ref_date
                )
            return self._search_with_text_query(
                db, cipher, parsed_query, reference_date=ref_date
            )

    def get_document(
        self,
        doc_id: str,
        *,
        include_trashed: bool = True,
    ) -> DocumentDetail:
        """Return one document's decrypted public metadata and operational state."""
        with closing(self._connect()) as db:
            cipher = self._require_ready_cipher(db)
            row = self._fetch_meta_row(db, doc_id)
            if not include_trashed and row["deleted_at"] is not None:
                raise DocumentNotFoundError()
            job_row = self._fetch_optional_job_row(db, doc_id)
        raw_meta, _ = _open_row_metadata_and_text(cipher, row, include_text=False)
        parsed = DocumentMetadata.from_stored(raw_meta)
        return _build_detail(row, job_row, parsed)

    def get_document_text(
        self,
        doc_id: str,
        *,
        page: int | None = None,
        offset: int = 0,
        limit: int = DEFAULT_TEXT_LIMIT,
    ) -> DocumentTextRange:
        """Return a bounded page/offset/character range of decrypted OCR text."""
        with closing(self._connect()) as db:
            cipher = self._require_ready_cipher(db)
            validate_text_range_params(page=page, offset=offset, limit=limit)
            row = self._fetch_meta_row(db, doc_id)
        raw_meta, text = _open_row_metadata_and_text(cipher, row, include_text=True)
        parsed = DocumentMetadata.from_stored(raw_meta)
        return slice_document_text(
            doc_id=row["id"],
            version=row["version"],
            text=text,
            metadata=parsed,
            page=page,
            offset=offset,
            limit=limit,
        )

    def correct_document(
        self,
        doc_id: str,
        *,
        expected_version: int,
        correction: DocumentCorrection | Mapping[str, Any],
    ) -> DocumentDetail:
        """Apply CAS-versioned public metadata corrections and atomically reindex terms."""
        with closing(self._connect()) as db:
            cipher = self._require_ready_cipher(db)
            validated = coerce_correction(correction)
            if type(expected_version) is not int or expected_version < 1:
                raise VersionConflictError()
            with transaction(db, write=True):
                row = self._fetch_document_row(db, doc_id)
                if row["version"] != expected_version:
                    raise VersionConflictError()
                if row["deleted_at"] is not None:
                    raise DocumentStateError("document_trashed")
                original, cur_meta, cur_text = cipher.open_document(
                    _row_sealed(row), doc_id=row["id"], version=row["version"]
                )
                next_meta, next_state, next_review = apply_correction_to_metadata(
                    cur_meta,
                    validated,
                    current_state=row["state"],
                    current_review_state=row["review_state"],
                )
                now = _utc_now()
                self._reseal_and_update_row(
                    db,
                    cipher,
                    row,
                    original=original,
                    metadata=next_meta,
                    text=cur_text,
                    state=next_state,
                    review_state=next_review,
                    last_error_code=row["last_error_code"],
                    deleted_at=None,
                    now=now,
                )
                _replace_document_terms(db, cipher, doc_id, next_meta, cur_text)
                updated_row = self._fetch_meta_row(db, doc_id)
                job_row = self._fetch_optional_job_row(db, doc_id)
                detail = _build_detail(
                    updated_row, job_row, DocumentMetadata.from_stored(next_meta)
                )
        _LOG.info(
            "documents: corrected doc_id=%s state=%s review_state=%s version=%d",
            detail.id,
            detail.state,
            detail.review_state,
            detail.version,
        )
        return detail

    def trash_document(
        self,
        doc_id: str,
        *,
        expected_version: int,
    ) -> DocumentSummary:
        """Move an active document to encrypted trash with CAS version check."""
        with closing(self._connect()) as db:
            cipher = self._require_ready_cipher(db)
            if type(expected_version) is not int or expected_version < 1:
                raise VersionConflictError()
            with transaction(db, write=True):
                row = self._fetch_document_row(db, doc_id)
                if row["version"] != expected_version:
                    raise VersionConflictError()
                if row["deleted_at"] is not None:
                    raise DocumentStateError("document_already_trashed")
                original, cur_meta, cur_text = cipher.open_document(
                    _row_sealed(row), doc_id=row["id"], version=row["version"]
                )
                now = _utc_now()
                self._reseal_and_update_row(
                    db,
                    cipher,
                    row,
                    original=original,
                    metadata=cur_meta,
                    text=cur_text,
                    state=row["state"],
                    review_state=row["review_state"],
                    last_error_code=row["last_error_code"],
                    deleted_at=now,
                    now=now,
                )
                summary = _row_summary(self._fetch_document_row(db, doc_id))
        _LOG.info(
            "documents: trashed doc_id=%s version=%d", summary.id, summary.version
        )
        return summary

    def restore_document(
        self,
        doc_id: str,
        *,
        expected_version: int,
    ) -> DocumentSummary:
        """Restore a trashed document back to active state with CAS version check."""
        with closing(self._connect()) as db:
            cipher = self._require_ready_cipher(db)
            if type(expected_version) is not int or expected_version < 1:
                raise VersionConflictError()
            with transaction(db, write=True):
                row = self._fetch_document_row(db, doc_id)
                if row["version"] != expected_version:
                    raise VersionConflictError()
                if row["deleted_at"] is None:
                    raise DocumentStateError("document_not_trashed")
                original, cur_meta, cur_text = cipher.open_document(
                    _row_sealed(row), doc_id=row["id"], version=row["version"]
                )
                now = _utc_now()
                self._reseal_and_update_row(
                    db,
                    cipher,
                    row,
                    original=original,
                    metadata=cur_meta,
                    text=cur_text,
                    state=row["state"],
                    review_state=row["review_state"],
                    last_error_code=row["last_error_code"],
                    deleted_at=None,
                    now=now,
                )
                _replace_document_terms(db, cipher, doc_id, cur_meta, cur_text)
                summary = _row_summary(self._fetch_document_row(db, doc_id))
        _LOG.info(
            "documents: restored doc_id=%s version=%d", summary.id, summary.version
        )
        return summary

    def purge_document(
        self,
        doc_id: str,
        *,
        expected_version: int,
        confirmation: str,
    ) -> PurgeReceipt:
        """Permanently delete a trashed document and cascade terms, jobs, and receipts."""
        with closing(self._connect()) as db:
            self._require_ready_cipher(db)
            if type(expected_version) is not int or expected_version < 1:
                raise VersionConflictError()
            with transaction(db, write=True):
                row = self._fetch_meta_row(db, doc_id)
                if row["version"] != expected_version:
                    raise VersionConflictError()
                if row["deleted_at"] is None:
                    raise DocumentStateError("document_not_trashed")
                expected_token = purge_confirmation_token(doc_id)
                if type(confirmation) is not str or not hmac.compare_digest(
                    confirmation, expected_token
                ):
                    raise DomainValidationError("invalid_purge_confirmation")
                now = _utc_now()
                cursor = db.execute(
                    "DELETE FROM documents WHERE id = ? AND version = ? AND deleted_at IS NOT NULL",
                    (doc_id, expected_version),
                )
                if cursor.rowcount != 1:
                    raise VersionConflictError()
        _LOG.info("documents: purged doc_id=%s version=%d", doc_id, expected_version)
        return PurgeReceipt(
            document_id=doc_id,
            purged_version=expected_version,
            purged_at=now,
        )

    def _collect_expired_trash_ids(
        self,
        db: sqlite3.Connection,
        *,
        cutoff: datetime,
        limit: int,
    ) -> tuple[list[str], bool]:
        rows = db.execute(
            "SELECT id, deleted_at FROM documents "
            "WHERE deleted_at IS NOT NULL "
            "ORDER BY deleted_at ASC, id ASC"
        ).fetchall()
        expired: list[str] = []
        for row in rows:
            if parse_utc_timestamp(row["deleted_at"]) <= cutoff:
                expired.append(row["id"])
                if len(expired) > limit:
                    return expired[:limit], True
        return expired, False

    def select_expired_trash(
        self,
        *,
        now: datetime | None = None,
        retention_days: int = TRASH_RETENTION_DAYS,
        limit: int = MAX_PURGE_BATCH,
    ) -> tuple[str, ...]:
        """Select trashed document IDs at or past the exact retention cutoff."""
        with closing(self._connect()) as db:
            self._require_ready_cipher(db)
            _, cutoff = validate_retention_params(
                now=now, retention_days=retention_days, limit=limit
            )
            expired, _ = self._collect_expired_trash_ids(db, cutoff=cutoff, limit=limit)
            return tuple(expired)

    def purge_expired_trash(
        self,
        *,
        now: datetime | None = None,
        retention_days: int = TRASH_RETENTION_DAYS,
        limit: int = MAX_PURGE_BATCH,
    ) -> ExpiredTrashPurgeResult:
        """Atomically purge trashed documents at or past the exact retention cutoff."""
        with closing(self._connect()) as db:
            self._require_ready_cipher(db)
            _, cutoff = validate_retention_params(
                now=now, retention_days=retention_days, limit=limit
            )
            cutoff_iso = cutoff.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            with transaction(db, write=True):
                expired, has_more = self._collect_expired_trash_ids(
                    db, cutoff=cutoff, limit=limit
                )
                for expired_id in expired:
                    db.execute(
                        "DELETE FROM documents WHERE id = ? AND deleted_at IS NOT NULL",
                        (expired_id,),
                    )
        _LOG.info("documents: trash_retention_purged count=%d", len(expired))
        return ExpiredTrashPurgeResult(
            purged_ids=tuple(expired),
            purged_count=len(expired),
            cutoff_at=cutoff_iso,
            has_more=has_more,
        )

    def reprocess_document(
        self,
        doc_id: str,
        *,
        expected_version: int,
    ) -> ReprocessReceipt:
        """Preserve confirmed fields, clear machine state, and enqueue one pending job."""
        with closing(self._connect()) as db:
            cipher = self._require_ready_cipher(db)
            if type(expected_version) is not int or expected_version < 1:
                raise VersionConflictError()
            with transaction(db, write=True):
                row = self._fetch_document_row(db, doc_id)
                if row["version"] != expected_version:
                    raise VersionConflictError()
                if row["deleted_at"] is not None:
                    raise DocumentStateError("document_trashed")
                job_row = self._fetch_optional_job_row(db, doc_id)
                if row["state"] == "processing" or (
                    job_row is not None and job_row["state"] in ("pending", "running")
                ):
                    raise DocumentStateError("document_processing")
                original, cur_meta, _cur_text = cipher.open_document(
                    _row_sealed(row), doc_id=row["id"], version=row["version"]
                )
                next_meta = prepare_reprocess_metadata(cur_meta)
                now = _utc_now()
                self._reseal_and_update_row(
                    db,
                    cipher,
                    row,
                    original=original,
                    metadata=next_meta,
                    text=None,
                    state="processing",
                    review_state="none",
                    last_error_code=None,
                    deleted_at=None,
                    now=now,
                )
                db.execute(
                    """
                    INSERT INTO document_jobs (
                        document_id, state, attempts, started_at, created_at, updated_at
                    ) VALUES (?, 'pending', 0, NULL, ?, ?)
                    ON CONFLICT(document_id) DO UPDATE SET
                        state = 'pending',
                        attempts = 0,
                        started_at = NULL,
                        created_at = excluded.created_at,
                        updated_at = excluded.updated_at
                    """,
                    (doc_id, now, now),
                )
                _replace_document_terms(db, cipher, doc_id, next_meta, None)
                receipt = ReprocessReceipt(
                    document=_row_summary(self._fetch_document_row(db, doc_id)),
                    job=_row_job(self._fetch_job_row(db, doc_id)),
                )
        _LOG.info(
            "documents: reprocess_queued doc_id=%s version=%d",
            receipt.document.id,
            receipt.document.version,
        )
        return receipt

    def list_reminder_candidates(
        self,
        *,
        after_id: str = "",
        limit: int = _LIST_DECRYPT_BATCH,
    ) -> tuple[ReminderCandidate, ...]:
        """Return one deterministic batch of active non-processing reminder candidates.

        Reads only encrypted metadata (never original bytes or OCR text) together
        with existing `reminder_receipts` for each candidate's current version,
        then closes the database connection before returning so callers never hold
        SQLite connections open across outbound activity HTTP requests.
        """
        if type(after_id) is not str:
            raise DomainValidationError("invalid_pagination")
        if type(limit) is not int or not (1 <= limit <= _LIST_DECRYPT_BATCH * 4):
            raise DomainValidationError("invalid_pagination")

        with closing(self._connect()) as db:
            cipher = self._require_ready_cipher(db)
            rows = db.execute(
                f"""
                SELECT {_META_SELECT_COLUMNS}
                FROM documents AS d
                WHERE d.deleted_at IS NULL
                  AND d.state != 'processing'
                  AND d.id > ?
                ORDER BY d.id ASC
                LIMIT ?
                """,
                (after_id, limit),
            ).fetchall()
            if not rows:
                return ()
            placeholders = ", ".join("?" for _ in rows)
            doc_ids = tuple(row["id"] for row in rows)
            receipt_rows = db.execute(
                f"""
                SELECT document_id, document_version, threshold, status
                FROM reminder_receipts
                WHERE document_id IN ({placeholders})
                """,
                doc_ids,
            ).fetchall()

        receipts_by_key: dict[tuple[str, int], dict[str, ReminderReceiptStatus]] = {}
        for r_row in receipt_rows:
            status = r_row["status"]
            if status not in REMINDER_RECEIPT_STATUSES:
                raise VaultCorruptionError()
            key = (r_row["document_id"], r_row["document_version"])
            receipts_by_key.setdefault(key, {})[r_row["threshold"]] = status

        candidates: list[ReminderCandidate] = []
        for row in rows:
            raw_meta, _ = _open_row_metadata_and_text(cipher, row, include_text=False)
            parsed = DocumentMetadata.from_stored(raw_meta)
            doc_receipts = receipts_by_key.get((row["id"], row["version"]), {})
            candidates.append(
                ReminderCandidate(
                    document_id=row["id"],
                    version=row["version"],
                    state=row["state"],
                    review_state=row["review_state"],
                    last_error_code=row["last_error_code"],
                    category=parsed.category,
                    expiry_date=parsed.expiry_date,
                    category_confirmed=parsed.confirmations.category,
                    expiry_date_confirmed=parsed.confirmations.expiry_date,
                    reminders_enabled=parsed.reminders_enabled,
                    receipts=MappingProxyType(dict(doc_receipts)),
                )
            )
        return tuple(candidates)

    def list_reminder_receipts(
        self,
        doc_id: str,
        *,
        document_version: int | None = None,
    ) -> tuple[ReminderReceipt, ...]:
        """Return stored reminder receipts for one opaque document id."""
        if type(doc_id) is not str or not _DOC_ID_RE.fullmatch(doc_id):
            raise DocumentNotFoundError()
        if document_version is not None and (
            type(document_version) is not int or document_version < 1
        ):
            raise ValueError("document_version must be a positive integer")
        with closing(self._connect()) as db:
            if document_version is None:
                rows = db.execute(
                    """
                    SELECT document_id, document_version, threshold, status,
                           event_external_id, emitted_at
                    FROM reminder_receipts
                    WHERE document_id = ?
                    ORDER BY document_version ASC, threshold ASC
                    """,
                    (doc_id,),
                ).fetchall()
            else:
                rows = db.execute(
                    """
                    SELECT document_id, document_version, threshold, status,
                           event_external_id, emitted_at
                    FROM reminder_receipts
                    WHERE document_id = ? AND document_version = ?
                    ORDER BY threshold ASC
                    """,
                    (doc_id, document_version),
                ).fetchall()
        out: list[ReminderReceipt] = []
        for row in rows:
            status = row["status"]
            if status not in REMINDER_RECEIPT_STATUSES:
                raise VaultCorruptionError()
            out.append(
                ReminderReceipt(
                    document_id=row["document_id"],
                    document_version=row["document_version"],
                    threshold=row["threshold"],
                    status=status,
                    event_external_id=row["event_external_id"],
                    emitted_at=row["emitted_at"],
                )
            )
        return tuple(out)

    def record_reminder_receipts(
        self,
        doc_id: str,
        *,
        document_version: int,
        emitted_threshold: str,
        event_external_id: str,
        emitted_at: str,
        skipped_thresholds: Sequence[str] = (),
    ) -> bool:
        """Atomically commit one emitted receipt and any skipped older thresholds.

        Must be called only after the activity service accepts the event (created
        or duplicate). Returns True if the emitted receipt was newly inserted,
        or False if it already existed or the document was permanently purged
        while the activity call was in flight.
        """
        deduped_skipped = _validate_reminder_receipt_inputs(
            doc_id,
            document_version=document_version,
            emitted_threshold=emitted_threshold,
            event_external_id=event_external_id,
            emitted_at=emitted_at,
            skipped_thresholds=skipped_thresholds,
        )

        with closing(self._connect()) as db:
            self._require_ready_cipher(db)
            with transaction(db, write=True):
                if (
                    db.execute(
                        "SELECT 1 FROM documents WHERE id = ?", (doc_id,)
                    ).fetchone()
                    is None
                ):
                    return False
                cursor = db.execute(
                    """
                    INSERT OR IGNORE INTO reminder_receipts (
                        document_id, document_version, threshold, status,
                        event_external_id, emitted_at
                    ) VALUES (?, ?, ?, 'emitted', ?, ?)
                    """,
                    (
                        doc_id,
                        document_version,
                        emitted_threshold,
                        event_external_id,
                        emitted_at,
                    ),
                )
                for skipped in deduped_skipped:
                    db.execute(
                        """
                        INSERT OR IGNORE INTO reminder_receipts (
                            document_id, document_version, threshold, status,
                            event_external_id, emitted_at
                        ) VALUES (?, ?, ?, 'skipped', NULL, NULL)
                        """,
                        (doc_id, document_version, skipped),
                    )
                return cursor.rowcount == 1

    def require_ready(self) -> None:
        """Fail closed with `VaultNotReadyError` or `VaultCorruptionError` unless ready."""
        with closing(self._connect()) as db:
            self._require_ready_cipher(db)

    def list_active_tax_metadata_batch(
        self,
        *,
        after: tuple[str, str] | None = None,
        limit: int = _LIST_DECRYPT_BATCH,
    ) -> tuple[TaxMetadataRecord, ...]:
        """Return one deterministic `(created_at ASC, id ASC)` batch of active metadata.

        Reads only encrypted metadata (never original BLOBs or OCR text) and closes
        the SQLite connection before decrypting each batch.
        """
        _validate_tax_batch_args(after, limit)
        with closing(self._connect()) as db:
            cipher = self._require_ready_cipher(db)
            if after is None:
                rows = db.execute(
                    f"""
                    SELECT {_TAX_META_SELECT_COLUMNS}
                    FROM documents AS d
                    WHERE d.deleted_at IS NULL
                    ORDER BY d.created_at ASC, d.id ASC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            else:
                rows = db.execute(
                    f"""
                    SELECT {_TAX_META_SELECT_COLUMNS}
                    FROM documents AS d
                    WHERE d.deleted_at IS NULL
                      AND (d.created_at, d.id) > (?, ?)
                    ORDER BY d.created_at ASC, d.id ASC
                    LIMIT ?
                    """,
                    (after[0], after[1], limit),
                ).fetchall()

        records: list[TaxMetadataRecord] = []
        for row in rows:
            raw_meta, _ = _open_row_metadata_and_text(cipher, row, include_text=False)
            parsed = DocumentMetadata.from_stored(raw_meta)
            records.append(
                TaxMetadataRecord(
                    id=row["id"],
                    state=row["state"],
                    review_state=row["review_state"],
                    version=row["version"],
                    source_kind=row["source_kind"],
                    mime=row["mime"],
                    ciphertext_size=row["ciphertext_size"],
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                    last_error_code=row["last_error_code"],
                    metadata=parsed,
                )
            )
        return tuple(records)

    def open_original_for_version(
        self,
        doc_id: str,
        *,
        expected_version: int,
        expected_mime: str | None = None,
    ) -> bytes:
        """Authenticate and decrypt one active document's original at an exact version.

        Fails closed before returning any plaintext if the document was trashed,
        purged, modified concurrently, has an unexpected MIME type, exceeds
        `MAX_DOCUMENT_BYTES`, or fails AES-256-GCM authentication.
        """
        if type(expected_version) is not int or expected_version < 1:
            raise VersionConflictError()
        with closing(self._connect()) as db:
            cipher = self._require_ready_cipher(db)
            row = self._fetch_document_row(db, doc_id)
        if row["deleted_at"] is not None:
            raise DocumentStateError("document_trashed")
        if row["version"] != expected_version:
            raise VersionConflictError()
        if expected_mime is not None and row["mime"] != expected_mime:
            raise VaultCorruptionError()
        sealed = _row_sealed(row)
        del row
        try:
            dek = cipher.unwrap_key(
                sealed.wrapped_dek, doc_id=doc_id, version=expected_version
            )
            original = cipher.open_field(
                dek,
                sealed.original,
                doc_id=doc_id,
                field="original",
                version=expected_version,
            )
        except VaultCorruptionError:
            _LOG.error("documents: vault_corrupted")
            raise
        del sealed
        if len(original) > MAX_DOCUMENT_BYTES:
            _LOG.error("documents: vault_corrupted")
            raise VaultCorruptionError()
        return original

    def get_tax_reminder_receipt(self, tax_year: int) -> TaxReminderReceipt | None:
        """Return the stored annual tax reminder receipt for `tax_year`, if any."""
        year = _validate_tax_year_key(tax_year)
        with closing(self._connect()) as db:
            row = db.execute(
                """
                SELECT tax_year, event_external_id, emitted_at
                FROM tax_reminder_receipts
                WHERE tax_year = ?
                """,
                (year,),
            ).fetchone()
        if row is None:
            return None
        return TaxReminderReceipt(
            tax_year=row["tax_year"],
            event_external_id=row["event_external_id"],
            emitted_at=row["emitted_at"],
        )

    def has_tax_reminder_receipt(self, tax_year: int) -> bool:
        """Check whether `tax:<year>` has already been committed (requires ready vault)."""
        year = _validate_tax_year_key(tax_year)
        with closing(self._connect()) as db:
            self._require_ready_cipher(db)
            row = db.execute(
                "SELECT 1 FROM tax_reminder_receipts WHERE tax_year = ?",
                (year,),
            ).fetchone()
        return row is not None

    def record_tax_reminder_receipt(
        self,
        tax_year: int,
        *,
        event_external_id: str,
        emitted_at: str,
    ) -> bool:
        """Atomically record one emitted annual `tax:<year>` receipt after activity accept."""
        year = _validate_tax_receipt_inputs(
            tax_year, event_external_id=event_external_id, emitted_at=emitted_at
        )
        with closing(self._connect()) as db:
            self._require_ready_cipher(db)
            with transaction(db, write=True):
                cursor = db.execute(
                    """
                    INSERT OR IGNORE INTO tax_reminder_receipts (
                        tax_year, event_external_id, emitted_at
                    ) VALUES (?, ?, ?)
                    """,
                    (year, event_external_id, emitted_at),
                )
                return cursor.rowcount == 1
