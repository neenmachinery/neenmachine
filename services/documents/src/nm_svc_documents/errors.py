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
        "unsupported_mime",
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
