"""Durable one-at-a-time document processing pipeline (NM-268 S2c).

Coordinates claim -> decrypt original -> local OCR -> deterministic local
classification -> one atomic finish through `DocumentStore`. Enforces serial
execution (one worker, no parallel jobs), zero plaintext temp files, and
strict content-free errors/logs/outcomes.
"""

from __future__ import annotations

import copy
import logging
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from .errors import (
    JobConflictError,
    OCRError,
    ProcessingCancelledError,
    ProcessingError,
    VaultCorruptionError,
    VaultNotReadyError,
    VersionConflictError,
)
from .ocr import (
    DEFAULT_TIMEOUT_SECONDS,
    MAX_OCR_BYTES,
    MAX_OCR_PAGES,
    OCRBackend,
    OCRResult,
    default_ocr_backend,
    is_cancellable_ocr_backend,
    validate_ocr_request,
)
from .rules import (
    CANONICAL_REASONS,
    DEFAULT_LOCALE,
    SUPPORTED_LOCALES,
    ClassificationResult,
    OCRPageProtocol,
    RulesInputError,
    classify_pages,
)
from .store import (
    ClaimedJob,
    DocumentRecord,
    DocumentState,
    DocumentStore,
    JobFinishResult,
    JobState,
    RecoveredJob,
    ReviewState,
)
from .vault import encode_metadata, encode_text

_LOG = logging.getLogger("nm_core.documents")

_CONFIRMABLE_FIELDS: tuple[str, ...] = (
    "category",
    "issue_date",
    "expiry_date",
    "tax_year",
)
_LOCALE_CANONICAL: dict[str, str] = {loc.lower(): loc for loc in SUPPORTED_LOCALES}


class ClassifierFn(Protocol):
    """Local deterministic classification callable matching `rules.classify_pages`."""

    def __call__(
        self,
        pages: Sequence[OCRPageProtocol],
        *,
        locale: str = DEFAULT_LOCALE,
    ) -> ClassificationResult: ...


@dataclass(frozen=True, slots=True)
class ProcessingOutcome:
    """Content-free operational summary returned by `DocumentProcessor.run_one()`."""

    document_id: str
    document_state: DocumentState
    review_state: ReviewState
    document_version: int
    job_state: JobState
    attempts: int
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class _ClaimedWork:
    cancelled: bool = False
    version_conflict: bool = False
    error_code: str | None = None
    ocr_result: OCRResult | None = None
    merged_metadata: dict[str, Any] | None = None
    needs_review: bool = False


def _normalize_locale(locale: str) -> str:
    if type(locale) is not str:
        raise RulesInputError("invalid_locale")
    canonical = _LOCALE_CANONICAL.get(locale.strip().replace("_", "-").lower())
    if canonical is None:
        raise RulesInputError("invalid_locale")
    return canonical


def _validate_processor_bounds(
    *,
    ocr_max_bytes: int,
    ocr_max_pages: int,
    ocr_timeout_seconds: float,
) -> float:
    validate_ocr_request(
        b"",
        "application/pdf",
        max_bytes=ocr_max_bytes,
        max_pages=ocr_max_pages,
        timeout_seconds=ocr_timeout_seconds,
    )
    return float(ocr_timeout_seconds)


def _ocr_summary_metadata(ocr_result: OCRResult) -> dict[str, Any]:
    """Build encrypted-only OCR quality/telemetry metadata without repeating OCR text."""
    return {
        "backend": ocr_result.backend,
        "mime": ocr_result.mime,
        "page_count": ocr_result.page_count,
        "truncated": ocr_result.truncated,
        "elapsed_ms": ocr_result.elapsed_ms,
        "peak_rss_mb": ocr_result.peak_rss_mb,
        "pages": [
            {
                "page_number": page.page_number,
                "source": page.source,
                "confidence": page.confidence,
                "char_count": len(page.text),
                "elapsed_ms": page.elapsed_ms,
            }
            for page in ocr_result.pages
        ],
    }


def _apply_truncation_policy(
    proposed: dict[str, Any], *, truncated: bool
) -> dict[str, Any]:
    if not truncated:
        return proposed
    adjusted = copy.deepcopy(proposed)
    adjusted["needs_review"] = True
    adjusted["confidence"] = round(min(float(adjusted["confidence"]), 0.45), 3)
    reasons = set(adjusted["reasons"])
    reasons.add("input_truncated")
    adjusted["reasons"] = [code for code in CANONICAL_REASONS if code in reasons]
    adjusted["confirmations"] = {field: False for field in _CONFIRMABLE_FIELDS}
    return adjusted


def build_processed_metadata(
    existing_metadata: dict[str, Any],
    *,
    ocr_result: OCRResult,
    classification: ClassificationResult,
) -> dict[str, Any]:
    """Merge OCR summary and deterministic proposals into encrypted metadata.

    Preserves existing intake/operator fields and never overwrites fields
    already marked confirmed in `existing_metadata["confirmations"]`.
    """
    proposed = _apply_truncation_policy(
        classification.to_metadata(), truncated=ocr_result.truncated
    )
    merged: dict[str, Any] = copy.deepcopy(existing_metadata)
    existing_confirmations = existing_metadata.get("confirmations")
    has_existing_conf = isinstance(existing_confirmations, dict)

    merged_confirmations: dict[str, bool] = {}
    for field in _CONFIRMABLE_FIELDS:
        if (
            has_existing_conf
            and existing_confirmations.get(field) is True
            and field in existing_metadata
        ):
            merged[field] = copy.deepcopy(existing_metadata[field])
            merged_confirmations[field] = True
        else:
            merged[field] = proposed[field]
            merged_confirmations[field] = bool(proposed["confirmations"][field])

    merged["rules_version"] = proposed["rules_version"]
    merged["confidence"] = proposed["confidence"]
    merged["category_confidence"] = proposed["category_confidence"]
    merged["ocr_confidence"] = proposed["ocr_confidence"]
    merged["needs_review"] = proposed["needs_review"]
    merged["confirmations"] = merged_confirmations
    merged["reasons"] = list(proposed["reasons"])
    merged["candidates"] = copy.deepcopy(proposed["candidates"])
    merged["proposals"] = copy.deepcopy(proposed)
    merged["ocr"] = _ocr_summary_metadata(ocr_result)
    return merged


def _outcome_from_finish(finished: JobFinishResult) -> ProcessingOutcome:
    return ProcessingOutcome(
        document_id=finished.document.id,
        document_state=finished.document.state,  # type: ignore[arg-type]
        review_state=finished.document.review_state,  # type: ignore[arg-type]
        document_version=finished.document.version,
        job_state=finished.job.state,  # type: ignore[arg-type]
        attempts=finished.job.attempts,
        error_code=finished.document.last_error_code,
    )


class DocumentProcessor:
    """Restart-safe, single-worker document processor behind deep store/OCR/rules seams."""

    def __init__(
        self,
        store: DocumentStore,
        *,
        ocr_backend: OCRBackend | None = None,
        classifier: ClassifierFn | None = None,
        locale: str = DEFAULT_LOCALE,
        ocr_max_bytes: int = MAX_OCR_BYTES,
        ocr_max_pages: int = MAX_OCR_PAGES,
        ocr_timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._store = store
        self._ocr: OCRBackend = (
            ocr_backend if ocr_backend is not None else default_ocr_backend()
        )
        self._classifier: ClassifierFn = (
            classifier if classifier is not None else classify_pages
        )
        self._locale = _normalize_locale(locale)
        self._ocr_max_bytes = ocr_max_bytes
        self._ocr_max_pages = ocr_max_pages
        self._ocr_timeout_seconds = _validate_processor_bounds(
            ocr_max_bytes=ocr_max_bytes,
            ocr_max_pages=ocr_max_pages,
            ocr_timeout_seconds=ocr_timeout_seconds,
        )
        self._lock = threading.Lock()
        self._cancel_lock = threading.Lock()
        self._cancel_event = threading.Event()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    @property
    def supports_cancellation(self) -> bool:
        """Return True iff the configured OCR backend implements CancellableOCRBackend."""
        return is_cancellable_ocr_backend(self._ocr)

    def require_cancellable_ocr(self) -> None:
        """Raise TypeError unless the configured OCR backend supports cancellation."""
        if not self.supports_cancellation:
            raise TypeError(
                "ProcessingRunner requires a CancellableOCRBackend implementing "
                "recognize(), cancel(), and reset_cancel()"
            )

    def cancel(self, *, timeout_seconds: float | None = None) -> bool:
        """Request operational cancellation linearized with final job publish.

        Returns True once cancellation has been applied under `_cancel_lock`,
        or False if an explicit `timeout_seconds` expired before acquiring it.
        """
        acquired = (
            self._cancel_lock.acquire()
            if timeout_seconds is None
            else self._cancel_lock.acquire(timeout=max(0.0, timeout_seconds))
        )
        if not acquired:
            return False
        try:
            self._cancel_event.set()
            if is_cancellable_ocr_backend(self._ocr):
                self._ocr.cancel()
            return True
        finally:
            self._cancel_lock.release()

    def reset_cancel(self) -> None:
        """Clear operational cancellation before starting a new processing cycle."""
        with self._cancel_lock:
            self._cancel_event.clear()
            if is_cancellable_ocr_backend(self._ocr):
                self._ocr.reset_cancel()

    def try_recover_on_startup(self) -> tuple[RecoveredJob, ...] | None:
        """Repair orphaned running jobs if locks are free; return None if busy."""
        if self._cancel_event.is_set():
            raise ProcessingCancelledError()
        if not self._lock.acquire(blocking=False):
            return None
        try:
            if self._cancel_event.is_set():
                raise ProcessingCancelledError()
            return self._store.try_recover_running_jobs()
        finally:
            self._lock.release()

    def recover_on_startup(self) -> tuple[RecoveredJob, ...]:
        """Repair orphaned running jobs from a dead worker; return () if busy."""
        recovered = self.try_recover_on_startup()
        return () if recovered is None else recovered

    def _process_payload(
        self,
        original: bytes,
        mime: str,
        existing_metadata: dict[str, Any],
    ) -> tuple[OCRResult, dict[str, Any], bool]:
        if self._cancel_event.is_set():
            raise ProcessingCancelledError()
        ocr_result = self._ocr.recognize(
            original,
            mime,
            max_bytes=self._ocr_max_bytes,
            max_pages=self._ocr_max_pages,
            timeout_seconds=self._ocr_timeout_seconds,
        )
        if self._cancel_event.is_set():
            raise ProcessingCancelledError()
        if not isinstance(ocr_result, OCRResult) or ocr_result.mime != mime:
            raise ProcessingError("processing_failed")
        classification = self._classifier(ocr_result.pages, locale=self._locale)
        if self._cancel_event.is_set():
            raise ProcessingCancelledError()
        if not isinstance(classification, ClassificationResult):
            raise ProcessingError("processing_failed")
        merged_metadata = build_processed_metadata(
            existing_metadata,
            ocr_result=ocr_result,
            classification=classification,
        )
        encode_metadata(merged_metadata)
        encode_text(ocr_result.text)
        needs_review = bool(classification.needs_review or ocr_result.truncated)
        return ocr_result, merged_metadata, needs_review

    def _map_processing_failure(self, code: str) -> _ClaimedWork:
        if self._cancel_event.is_set():
            return _ClaimedWork(cancelled=True)
        return _ClaimedWork(error_code=code)

    def _release_cancelled_claim(self, claim: ClaimedJob) -> None:
        self._store.release_job_on_cancel(
            claim.document_id,
            expected_attempts=claim.attempts,
        )

    def _open_claimed_document(self, claim: ClaimedJob) -> DocumentRecord:
        if self._cancel_event.is_set():
            raise ProcessingCancelledError()
        record = self._store.open_document(claim.document_id)
        if self._cancel_event.is_set():
            raise ProcessingCancelledError()
        if record.summary.version != claim.document_version:
            raise VersionConflictError()
        return record

    def _load_or_fail(
        self, claim: ClaimedJob
    ) -> tuple[DocumentRecord | None, _ClaimedWork | None]:
        try:
            return self._open_claimed_document(claim), None
        except VaultCorruptionError, VaultNotReadyError:
            raise
        except ProcessingCancelledError:
            return None, _ClaimedWork(cancelled=True)
        except VersionConflictError:
            if self._cancel_event.is_set():
                return None, _ClaimedWork(cancelled=True)
            return None, _ClaimedWork(version_conflict=True)
        except Exception:  # noqa: BLE001 - fail closed into fixed processing_failed
            return None, self._map_processing_failure("processing_failed")

    def _evaluate_payload(
        self,
        record: DocumentRecord,
        mime: str,
    ) -> _ClaimedWork:
        """Run local OCR and rules, mapping unexpected exceptions to processing_failed.

        Returns a value outside the `except` block so any subsequent raised
        exception has both `__cause__` and `__context__` equal to None.
        """
        try:
            ocr_result, merged_metadata, needs_review = self._process_payload(
                record.original,
                mime,
                record.metadata,
            )
        except ProcessingCancelledError:
            return _ClaimedWork(cancelled=True)
        except (OCRError, ProcessingError) as exc:
            return self._map_processing_failure(exc.code)
        except Exception:  # noqa: BLE001 - fail closed into fixed processing_failed
            return self._map_processing_failure("processing_failed")
        return _ClaimedWork(
            ocr_result=ocr_result,
            merged_metadata=merged_metadata,
            needs_review=needs_review,
        )

    def _publish_job_result(
        self,
        claim: ClaimedJob,
        *,
        error_code: str | None,
        ocr_result: OCRResult | None,
        merged_metadata: dict[str, Any] | None,
        needs_review: bool,
    ) -> JobFinishResult:
        conflict_type: type[VersionConflictError | JobConflictError] | None = None
        try:
            if error_code is not None:
                return self._store.fail_job(
                    claim.document_id,
                    expected_version=claim.document_version,
                    expected_attempts=claim.attempts,
                    error_code=error_code,
                )
            assert ocr_result is not None and merged_metadata is not None
            next_state: DocumentState = "needs_review" if needs_review else "ready"
            next_review: ReviewState = "pending" if needs_review else "none"
            finished = self._store.complete_job(
                claim.document_id,
                expected_version=claim.document_version,
                expected_attempts=claim.attempts,
                metadata=merged_metadata,
                text=ocr_result.text,
                state=next_state,
                review_state=next_review,
            )
        except VersionConflictError:
            conflict_type = VersionConflictError
        except JobConflictError:
            conflict_type = JobConflictError
        else:
            _LOG.info(
                "documents: job_completed doc_id=%s state=%s review_state=%s "
                "version=%d pages=%d truncated=%s",
                finished.document.id,
                finished.document.state,
                finished.document.review_state,
                finished.document.version,
                ocr_result.page_count,
                ocr_result.truncated,
            )
            return finished

        assert conflict_type is not None
        self._store.release_job_on_conflict(
            claim.document_id,
            expected_attempts=claim.attempts,
        )
        raise conflict_type()

    def _commit_or_cancel(
        self, claim: ClaimedJob, work: _ClaimedWork
    ) -> ProcessingOutcome:
        # Linearize cancellation with final publish under `_cancel_lock`:
        # either cancel wins (no publish, claim restored to pending/attempts)
        # or publish commits before cancel proceeds.
        with self._cancel_lock:
            if self._cancel_event.is_set():
                cancel_won = True
                finished: JobFinishResult | None = None
            else:
                cancel_won = False
                finished = self._publish_job_result(
                    claim,
                    error_code=work.error_code,
                    ocr_result=work.ocr_result,
                    merged_metadata=work.merged_metadata,
                    needs_review=work.needs_review,
                )
        if cancel_won:
            self._release_cancelled_claim(claim)
            raise ProcessingCancelledError()
        assert finished is not None
        return _outcome_from_finish(finished)

    def _run_one_locked(self) -> ProcessingOutcome | None:
        if self._cancel_event.is_set():
            raise ProcessingCancelledError()
        claim = self._store.claim_next_job()
        if claim is None:
            return None
        record, work = self._load_or_fail(claim)
        if work is None:
            assert record is not None
            work = self._evaluate_payload(record, claim.mime)
        if work.version_conflict:
            self._store.release_job_on_conflict(
                claim.document_id,
                expected_attempts=claim.attempts,
            )
            raise VersionConflictError()
        if work.cancelled:
            self._release_cancelled_claim(claim)
            raise ProcessingCancelledError()
        return self._commit_or_cancel(claim, work)

    def run_one(self) -> ProcessingOutcome | None:
        """Process at most one pending document end-to-end; return None if idle or busy."""
        if self._cancel_event.is_set():
            raise ProcessingCancelledError()
        if not self._lock.acquire(blocking=False):
            return None
        try:
            if self._cancel_event.is_set():
                raise ProcessingCancelledError()
            with self._store.try_worker_lease() as acquired:
                if not acquired:
                    return None
                return self._run_one_locked()
        finally:
            self._lock.release()
