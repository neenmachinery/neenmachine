"""Encrypted SQLite store and internal intake seam for the documents service.

All originals, metadata, and OCR text live exclusively as AES-256-GCM ciphertext
BLOBs inside `documents.db`. No plaintext temp files or sidecars are written.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, Literal

from nm_core.config import data_dir
from nm_core.db import BUSY_TIMEOUT, connect, transaction

from .errors import (
    DocumentNotFoundError,
    InvalidIntakeError,
    VaultCorruptionError,
    VaultNotReadyError,
    VersionConflictError,
)
from .keychain import default_key_adapter
from .keys import (
    UNAVAILABLE_KEY_STATUSES,
    KeyAdapter,
    KeyStatus,
    Readiness,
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
_READ_CHUNK_BYTES = 64 * 1024
_MAX_SOURCE_REF_CHARS = 512

SourceKind = Literal["web", "imessage"]
DocumentState = Literal["processing", "ready", "needs_review", "failed"]
ReviewState = Literal["none", "pending", "reviewed"]
JobState = Literal["pending", "running", "done", "failed"]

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

_DOC_ID_RE = re.compile(r"^doc_[0-9a-f]{32}$")
_ERROR_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_UNSET = object()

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
    """
    CREATE TABLE IF NOT EXISTS reminder_receipts (
        document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        document_version INTEGER NOT NULL CHECK (document_version >= 1),
        threshold TEXT NOT NULL,
        event_external_id TEXT NOT NULL UNIQUE,
        emitted_at TEXT NOT NULL,
        PRIMARY KEY (document_id, document_version, threshold)
    )
    """,
)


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
        """Create schema idempotently, tighten file permissions, and load key state."""
        with closing(self._connect()) as db, transaction(db, write=True):
            for stmt in _SCHEMA_STATEMENTS:
                db.execute(stmt)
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
            if row is None:
                return None
            return JobRecord(
                document_id=row["document_id"],
                state=row["state"],
                attempts=row["attempts"],
                started_at=row["started_at"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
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
