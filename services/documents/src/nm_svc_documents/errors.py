"""Fixed, content-free error types for the documents vault.

Errors carry only allowlisted fixed status/error codes so plaintext, filenames,
document ids, keys, and digests never appear in exceptions or logs.
"""

from __future__ import annotations

from nm_core.errors import SafeError

NOT_READY_CODES = frozenset({"setup_required", "key_unavailable"})
KEY_LIFECYCLE_ERROR_CODES = frozenset(
    {
        "invalid_recovery_key",
        "key_already_exists",
        "key_missing",
        "keychain_locked",
        "keychain_auth_failed",
        "keychain_missing",
        "keychain_error",
        "key_unavailable",
        "recovery_output_failed",
        "self_test_failed",
        "vault_already_initialized",
        "vault_corrupted",
        "terminal_required",
    }
)
INTAKE_ERROR_CODES = frozenset(
    {
        "invalid_source_kind",
        "invalid_source_ref",
        "invalid_query",
        "unsupported_mime",
        "mime_mismatch",
        "unsupported_content_encoding",
        "invalid_content_length",
        "incomplete_body",
        "empty_document",
        "file_too_large",
        "invalid_metadata",
        "invalid_text",
        "invalid_state",
        "invalid_review_state",
    }
)
OCR_CHILD_ERROR_CODES = frozenset(
    {
        "file_too_large",
        "unsupported_mime",
        "corrupt_image",
        "image_dimensions_exceeded",
        "corrupt_pdf",
        "password_protected_pdf",
        "page_limit_exceeded",
        "render_failed",
        "vision_failed",
        "ocr_timeout",
    }
)
OCR_ERROR_CODES = OCR_CHILD_ERROR_CODES | frozenset({"ocr_worker_failed"})
TERMINAL_OCR_ERROR_CODES = frozenset(
    {
        "unsupported_mime",
        "password_protected_pdf",
        "corrupt_pdf",
        "corrupt_image",
        "file_too_large",
        "page_limit_exceeded",
        "image_dimensions_exceeded",
    }
)
RETRYABLE_OCR_ERROR_CODES = OCR_ERROR_CODES - TERMINAL_OCR_ERROR_CODES
WORKER_ERROR_CODES = frozenset({"processing_failed", "worker_interrupted"})
PROCESSING_ERROR_CODES = OCR_ERROR_CODES | WORKER_ERROR_CODES
DOMAIN_VALIDATION_ERROR_CODES = frozenset(
    {
        "unknown_field",
        "empty_correction",
        "invalid_display_name",
        "invalid_category",
        "invalid_tags",
        "invalid_date",
        "expiry_before_issue",
        "category_expiry_mismatch",
        "category_tax_year_mismatch",
        "invalid_tax_year",
        "invalid_confirmations",
        "invalid_reminders_enabled",
        "invalid_search_query",
        "invalid_filter",
        "invalid_pagination",
        "invalid_text_range",
        "invalid_purge_confirmation",
        "invalid_retention",
    }
)
DOCUMENT_STATE_ERROR_CODES = frozenset(
    {
        "document_trashed",
        "document_not_trashed",
        "document_already_trashed",
        "document_processing",
    }
)


def is_retryable_error_code(code: str) -> bool:
    """Return True iff a fixed processing error code is eligible for retry."""
    return type(code) is str and code in (
        RETRYABLE_OCR_ERROR_CODES | WORKER_ERROR_CODES
    )


class VaultError(SafeError):
    """Base error with a fixed content-free code (`str(exc) == exc.code`)."""

    code: str

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class VaultNotReadyError(VaultError):
    """Vault cannot accept intake or decrypt because setup or key is unavailable."""

    def __init__(self, code: str) -> None:
        if code not in NOT_READY_CODES:
            raise ValueError(f"unsupported readiness code: {code!r}")
        super().__init__(code)


class VaultCorruptionError(VaultError):
    """Authentication, key, nonce, AAD, or ciphertext integrity failure (fail closed)."""

    def __init__(self) -> None:
        super().__init__("vault_corrupted")


class DocumentNotFoundError(VaultError):
    """Requested document id does not exist."""

    def __init__(self) -> None:
        super().__init__("document_not_found")


class VersionConflictError(VaultError):
    """Compare-and-set document version did not match the current row."""

    def __init__(self) -> None:
        super().__init__("version_conflict")


class InvalidIntakeError(VaultError):
    """Operational intake or update argument/payload violated validation rules."""

    def __init__(self, code: str) -> None:
        if code not in INTAKE_ERROR_CODES:
            raise ValueError(f"unsupported intake error code: {code!r}")
        super().__init__(code)


class KeyLifecycleError(VaultError):
    """Fixed, content-free error raised by vault key lifecycle operations."""

    def __init__(self, code: str) -> None:
        if code not in KEY_LIFECYCLE_ERROR_CODES:
            raise ValueError(f"unsupported key lifecycle error code: {code!r}")
        super().__init__(code)


class OCRError(VaultError):
    """Fixed, content-free OCR error (never carries stderr, OCR text, or filenames)."""

    def __init__(self, code: str) -> None:
        if type(code) is not str or code not in OCR_ERROR_CODES:
            raise ValueError(f"unsupported OCR error code: {code!r}")
        super().__init__(code)


class JobConflictError(VaultError):
    """Job row was missing or not in the expected running/attempt lease state."""

    def __init__(self) -> None:
        super().__init__("job_conflict")


class ProcessingError(VaultError):
    """Fixed, content-free document processing error."""

    def __init__(self, code: str) -> None:
        if type(code) is not str or code not in PROCESSING_ERROR_CODES:
            raise ValueError("unsupported processing error code")
        super().__init__(code)


class ProcessingCancelledError(VaultError):
    """Operational cancellation signal; never persisted as a failure code."""

    def __init__(self) -> None:
        super().__init__("processing_cancelled")


class DomainValidationError(VaultError):
    """Fixed, content-free validation error for public domain requests."""

    def __init__(self, code: str) -> None:
        if type(code) is not str or code not in DOMAIN_VALIDATION_ERROR_CODES:
            raise ValueError("unsupported domain validation error code")
        super().__init__(code)


class DocumentStateError(VaultError):
    """Fixed, content-free lifecycle conflict for an invalid document transition."""

    def __init__(self, code: str) -> None:
        if type(code) is not str or code not in DOCUMENT_STATE_ERROR_CODES:
            raise ValueError("unsupported document state error code")
        super().__init__(code)
