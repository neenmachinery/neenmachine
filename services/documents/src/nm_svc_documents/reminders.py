"""Deterministic expiry/failure reminder scans and activity emission (NM-268 R5).

Design invariants:
- No direct texting, no iMessage/Linq/agent imports, no provider/LLM judge, no
  quiet hours, cooldowns, or digests. This module emits strictly non-sensitive
  activity events over loopback (`POST /activity/api/events`) and commits
  durable `reminder_receipts` rows in `documents.db` only after activity
  accepts the event (created or duplicate).
- Expiry policies:
  - `identity`, `passport`, `driver_licence`, `lease`: 180d, 90d, 30d, 7d, expired.
  - `warranty`, `insurance`: 30d, 7d, expired.
  - `tax_receipt`, `other`, or unconfirmed/disabled/trashed/processing: none.
- Nearest-threshold catch-up: each scan chooses only the single nearest reached
  threshold for `(document_id, document_version)`. If already recorded (emitted
  or skipped), nothing is emitted. Otherwise it emits only that nearest
  threshold and, after activity accepts, atomically commits it as `emitted` and
  all unrecorded older reached thresholds as `skipped` (with NULL activity
  external id and timestamp).
- Safe external IDs:
  - `expiry:<id>:<version>:<threshold>`
  - `failed:<id>:<version>`
  - `tax:<year>` (pure builder ready for R6)
- Safe scalar extras only: opaque document id, fixed category/threshold/reason,
  ISO expiry date, or tax year and counts. Never filenames, display names, tags,
  OCR text, person names, document numbers, source refs, paths, or key bytes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from http.client import HTTPConnection, HTTPException
from types import MappingProxyType
from typing import Any, Protocol

from nm_core.errors import SafeError
from nm_core.manifest import LOOPBACK, Manifest, discover
from nm_core.web import REPO_ROOT

from .errors import (
    PROCESSING_ERROR_CODES,
    VaultCorruptionError,
    VaultError,
    VaultNotReadyError,
)
from .models import (
    ExpiredTrashPurgeResult,
    parse_utc_timestamp,
)
from .rules import (
    EXPIRY_CATEGORIES,
    MAX_DATE_YEAR,
    MAX_TAX_YEAR,
    MIN_DATE_YEAR,
    MIN_TAX_YEAR,
)
from .store import (
    REMINDER_EXPIRY_THRESHOLDS,
    DocumentStore,
    ReminderCandidate,
    ReminderReceiptStatus,
    default_db_path,
    inspect_db_state,
)
from .tax import (
    TAX_REMINDER_DAY,
    TAX_REMINDER_MONTH,
    count_tax_year_buckets,
    target_prior_tax_year,
)

_LOG = logging.getLogger("nm_core.documents")

ACTIVITY_SOURCE = "documents"
EVENT_KIND_EXPIRY_DUE = "expiry_due"
EVENT_KIND_DOCUMENT_FAILED = "document_failed"
EVENT_KIND_TAX_PACKET_DUE = "tax_packet_due"

TITLE_EXPIRY_DUE = "Document expiry reminder due"
TITLE_DOCUMENT_FAILED = "Document processing failed"
TITLE_TAX_PACKET_DUE = "Annual tax packet due"

DEFAULT_ACTIVITY_TIMEOUT_SECONDS = 3.0
MAX_ACTIVITY_RESPONSE_BYTES = 64 * 1024
DEFAULT_CATCH_UP_ATTEMPTS = 5
DEFAULT_CATCH_UP_RETRY_SECONDS = 30.0
_SCAN_BATCH_SIZE = 64
_MAX_PURGE_PASSES = 20

_DOC_ID_RE = re.compile(r"^doc_[0-9a-f]{32}$")
_ISO_DATE_RE = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})$")

_SCHEDULED_LOCK = threading.Lock()


@dataclass(frozen=True, slots=True)
class ThresholdSpec:
    """One ordered expiry reminder threshold (days before expiry; 0 = expired)."""

    name: str
    days_before: int


# Furthest-to-nearest order: the last reached threshold is always the nearest.
IDENTITY_LEASE_THRESHOLDS: tuple[ThresholdSpec, ...] = (
    ThresholdSpec("180d", 180),
    ThresholdSpec("90d", 90),
    ThresholdSpec("30d", 30),
    ThresholdSpec("7d", 7),
    ThresholdSpec("expired", 0),
)
WARRANTY_INSURANCE_THRESHOLDS: tuple[ThresholdSpec, ...] = (
    ThresholdSpec("30d", 30),
    ThresholdSpec("7d", 7),
    ThresholdSpec("expired", 0),
)
EXPIRY_POLICY_BY_CATEGORY: Mapping[str, tuple[ThresholdSpec, ...]] = MappingProxyType(
    {
        "identity": IDENTITY_LEASE_THRESHOLDS,
        "passport": IDENTITY_LEASE_THRESHOLDS,
        "driver_licence": IDENTITY_LEASE_THRESHOLDS,
        "lease": IDENTITY_LEASE_THRESHOLDS,
        "warranty": WARRANTY_INSURANCE_THRESHOLDS,
        "insurance": WARRANTY_INSURANCE_THRESHOLDS,
    }
)
assert frozenset(EXPIRY_POLICY_BY_CATEGORY) == EXPIRY_CATEGORIES


class ActivityUnavailableError(SafeError):
    """Fixed, content-free error when the activity service cannot accept an event."""

    code: str
    retryable: bool

    def __init__(self, code: str, *, retryable: bool = True) -> None:
        self.code = code
        self.retryable = retryable
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class ActivityIngestReceipt:
    """Validated acknowledgement from `POST /activity/api/events`."""

    event_id: int
    created: bool


class ActivityIngestClient(Protocol):
    """Seam for posting one host-produced activity event."""

    def ingest(self, event: Mapping[str, Any]) -> ActivityIngestReceipt: ...


@dataclass(frozen=True, slots=True)
class ExpiryDecision:
    """Nearest unsent threshold to emit plus unrecorded older thresholds to skip."""

    threshold: str
    skipped_thresholds: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TaxReminderScanResult:
    """Content-free outcome for one annual prior-year tax reminder check."""

    tax_year: int | None = None
    emitted: bool = False
    duplicate_accepted: bool = False
    activity_error: bool = False
    already_recorded: bool = False


@dataclass(frozen=True, slots=True)
class ReminderScanResult:
    """Content-free counters for one reminder and failure scan pass."""

    scanned: int = 0
    emitted_expiry: int = 0
    emitted_failed: int = 0
    duplicate_accepted: int = 0
    skipped_thresholds: int = 0
    activity_errors: int = 0
    interrupted: bool = False
    emitted_tax: int = 0

    @property
    def emitted_total(self) -> int:
        return self.emitted_expiry + self.emitted_failed + self.emitted_tax


def _validate_doc_id(document_id: str) -> str:
    if type(document_id) is not str or _DOC_ID_RE.fullmatch(document_id) is None:
        raise ValueError("invalid opaque document_id")
    return document_id


def _validate_version(document_version: int) -> int:
    if type(document_version) is not int or document_version < 1:
        raise ValueError("document_version must be a positive integer")
    return document_version


def _validate_iso_date(value: str) -> date:
    if type(value) is not str:
        raise ValueError("expiry_date must be an ISO YYYY-MM-DD string")
    match = _ISO_DATE_RE.fullmatch(value)
    if match is None:
        raise ValueError("expiry_date must be an ISO YYYY-MM-DD string")
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    if not (MIN_DATE_YEAR <= year <= MAX_DATE_YEAR):
        raise ValueError("expiry_date year out of bounds")
    return date(year, month, day)


def _format_utc_timestamp(value: datetime | None) -> tuple[datetime, str]:
    if value is None:
        resolved = datetime.now(UTC)
    else:
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise ValueError("now must be a timezone-aware datetime")
        resolved = value.astimezone(UTC)
    return resolved, resolved.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _resolve_reference_date(
    effective_now: datetime,
    reference_date: date | None,
) -> date:
    if reference_date is None:
        return effective_now.astimezone(UTC).date()
    if type(reference_date) is not date:
        raise ValueError("reference_date must be a date, not datetime")
    return reference_date


def normalize_failure_reason(last_error_code: str | None) -> str:
    """Map an operational error code to the strict fixed `PROCESSING_ERROR_CODES` enum."""
    if type(last_error_code) is str and last_error_code in PROCESSING_ERROR_CODES:
        return last_error_code
    return "processing_failed"


def needs_failure_event(candidate: ReminderCandidate) -> bool:
    """Return True iff an active terminally failed unreviewed version has no receipt."""
    return (
        candidate.state == "failed"
        and candidate.review_state != "reviewed"
        and "failed" not in candidate.receipts
    )


def select_expiry_threshold(
    category: str | None,
    expiry_date: str | None,
    *,
    reference_date: date,
    existing_receipts: Mapping[str, ReminderReceiptStatus],
    category_confirmed: bool = True,
    expiry_date_confirmed: bool = True,
    reminders_enabled: bool = True,
) -> ExpiryDecision | None:
    """Select the single nearest unsent expiry threshold and older thresholds to skip.

    Returns None when reminders are disabled, category or expiry date is missing
    or unconfirmed, the category has no expiry policy, no threshold has been
    reached yet, or the nearest reached threshold is already recorded (emitted
    or skipped).
    """
    if type(reference_date) is not date:
        raise ValueError("reference_date must be a date, not datetime")
    if (
        not reminders_enabled
        or not category_confirmed
        or not expiry_date_confirmed
        or category is None
        or expiry_date is None
    ):
        return None
    policy = EXPIRY_POLICY_BY_CATEGORY.get(category)
    if policy is None:
        return None
    parsed_expiry = _validate_iso_date(expiry_date)
    days_until = (parsed_expiry - reference_date).days
    reached = tuple(spec.name for spec in policy if days_until <= spec.days_before)
    if not reached:
        return None
    nearest = reached[-1]
    nearest_idx = len(reached) - 1
    if any(spec.name in existing_receipts for spec in policy[nearest_idx:]):
        return None
    skipped = tuple(
        threshold for threshold in reached[:-1] if threshold not in existing_receipts
    )
    return ExpiryDecision(threshold=nearest, skipped_thresholds=skipped)


def build_expiry_due_event(
    *,
    document_id: str,
    document_version: int,
    category: str,
    expiry_date: str,
    threshold: str,
    occurred_at: str,
) -> dict[str, Any]:
    """Construct a strict, content-free `documents`/`expiry_due` activity payload."""
    doc_id = _validate_doc_id(document_id)
    version = _validate_version(document_version)
    policy = EXPIRY_POLICY_BY_CATEGORY.get(category)
    if policy is None:
        raise ValueError("unsupported expiry reminder category")
    allowed_thresholds = {spec.name for spec in policy}
    if type(threshold) is not str or threshold not in allowed_thresholds:
        raise ValueError("unsupported expiry reminder threshold for category")
    _validate_iso_date(expiry_date)
    parse_utc_timestamp(occurred_at)
    return {
        "source": ACTIVITY_SOURCE,
        "kind": EVENT_KIND_EXPIRY_DUE,
        "title": TITLE_EXPIRY_DUE,
        "occurred_at": occurred_at,
        "external_id": f"expiry:{doc_id}:{version}:{threshold}",
        "extra": {
            "document_id": doc_id,
            "category": category,
            "expiry_date": expiry_date,
            "threshold": threshold,
        },
    }


def build_document_failed_event(
    *,
    document_id: str,
    document_version: int,
    reason: str | None,
    occurred_at: str,
) -> dict[str, Any]:
    """Construct a strict, content-free `documents`/`document_failed` activity payload."""
    doc_id = _validate_doc_id(document_id)
    version = _validate_version(document_version)
    fixed_reason = normalize_failure_reason(reason)
    parse_utc_timestamp(occurred_at)
    return {
        "source": ACTIVITY_SOURCE,
        "kind": EVENT_KIND_DOCUMENT_FAILED,
        "title": TITLE_DOCUMENT_FAILED,
        "occurred_at": occurred_at,
        "external_id": f"failed:{doc_id}:{version}",
        "extra": {
            "document_id": doc_id,
            "reason": fixed_reason,
        },
    }


def build_tax_packet_due_event(
    *,
    tax_year: int,
    included_count: int,
    needs_review_count: int,
    unassigned_count: int,
    occurred_at: str,
) -> dict[str, Any]:
    """Construct a strict, content-free `documents`/`tax_packet_due` activity payload."""
    if type(tax_year) is not int or not (MIN_TAX_YEAR <= tax_year <= MAX_TAX_YEAR):
        raise ValueError("tax_year out of bounds")
    for count in (included_count, needs_review_count, unassigned_count):
        if type(count) is not int or count < 0:
            raise ValueError("tax counts must be non-negative integers")
    parse_utc_timestamp(occurred_at)
    return {
        "source": ACTIVITY_SOURCE,
        "kind": EVENT_KIND_TAX_PACKET_DUE,
        "title": TITLE_TAX_PACKET_DUE,
        "occurred_at": occurred_at,
        "external_id": f"tax:{tax_year}",
        "extra": {
            "tax_year": tax_year,
            "included_count": included_count,
            "needs_review_count": needs_review_count,
            "unassigned_count": unassigned_count,
        },
    }


def _discover_activity_manifest() -> Manifest | None:
    manifests = {item.name: item for item in discover(REPO_ROOT)}
    return manifests.get("activity")


def _parse_activity_receipt(raw: bytes) -> ActivityIngestReceipt:
    try:
        parsed = json.loads(raw.decode("utf-8", errors="strict"))
    except UnicodeDecodeError, ValueError:
        raise ActivityUnavailableError(
            "activity_invalid_response", retryable=True
        ) from None
    if not isinstance(parsed, dict):
        raise ActivityUnavailableError("activity_invalid_response", retryable=True)
    event_id = parsed.get("id")
    created = parsed.get("created")
    if type(event_id) is not int or event_id <= 0 or type(created) is not bool:
        raise ActivityUnavailableError("activity_invalid_response", retryable=True)
    return ActivityIngestReceipt(event_id=event_id, created=created)


class LoopbackActivityClient:
    """Loopback-only HTTP client for `POST /activity/api/events`."""

    def __init__(
        self,
        *,
        manifest: Manifest | None = None,
        manifest_loader: Callable[[], Manifest | None] | None = None,
        timeout_seconds: float = DEFAULT_ACTIVITY_TIMEOUT_SECONDS,
    ) -> None:
        if (
            type(timeout_seconds) not in (int, float)
            or not math.isfinite(float(timeout_seconds))
            or float(timeout_seconds) <= 0.0
        ):
            raise ValueError("timeout_seconds must be a positive finite number")
        self._manifest = manifest
        self._manifest_loader = manifest_loader or _discover_activity_manifest
        self._timeout_seconds = float(timeout_seconds)

    def _resolve_target(self) -> tuple[int, str]:
        target = self._manifest or self._manifest_loader()
        if target is None:
            raise ActivityUnavailableError("activity_not_configured", retryable=True)
        if target.host != LOOPBACK:
            raise ActivityUnavailableError("activity_invalid_host", retryable=False)
        return target.port, f"{target.route}/api/events"

    def ingest(self, event: Mapping[str, Any]) -> ActivityIngestReceipt:
        port, path = self._resolve_target()
        body = json.dumps(dict(event), separators=(",", ":"), allow_nan=False).encode(
            "utf-8"
        )
        conn = HTTPConnection(LOOPBACK, port, timeout=self._timeout_seconds)
        try:
            conn.request(
                "POST",
                path,
                body=body,
                headers={"Content-Type": "application/json"},
            )
            with conn.getresponse() as response:
                status = response.status
                raw = response.read(MAX_ACTIVITY_RESPONSE_BYTES + 1)
        except OSError, HTTPException, TimeoutError:
            raise ActivityUnavailableError(
                "activity_unreachable", retryable=True
            ) from None
        finally:
            conn.close()

        if len(raw) > MAX_ACTIVITY_RESPONSE_BYTES:
            raise ActivityUnavailableError(
                "activity_response_too_large", retryable=True
            )
        if not 200 <= status < 300:
            raise ActivityUnavailableError(
                "activity_http_error",
                retryable=status >= 500 or status == 429,
            )
        return _parse_activity_receipt(raw)


def default_activity_client() -> ActivityIngestClient:
    """Construct the default loopback activity ingest client."""
    return LoopbackActivityClient()


def _deliver_event(
    client: ActivityIngestClient,
    event: Mapping[str, Any],
) -> ActivityIngestReceipt:
    try:
        receipt = client.ingest(event)
    except ActivityUnavailableError:
        raise
    except OSError, HTTPException, TimeoutError:
        raise ActivityUnavailableError("activity_unreachable", retryable=True) from None
    if (
        not isinstance(receipt, ActivityIngestReceipt)
        or type(receipt.event_id) is not int
        or receipt.event_id <= 0
        or type(receipt.created) is not bool
    ):
        raise ActivityUnavailableError("activity_invalid_response", retryable=True)
    return receipt


def _emit_one(
    store: DocumentStore,
    client: ActivityIngestClient,
    *,
    doc_id: str,
    version: int,
    threshold: str,
    event: Mapping[str, Any],
    occurred_at: str,
    skipped_thresholds: tuple[str, ...] = (),
) -> tuple[bool, bool, bool]:
    """Post one event and commit its receipt(s) only after created-or-duplicate acceptance.

    Returns `(accepted, was_duplicate, stop_scan)`.
    """
    try:
        receipt = _deliver_event(client, event)
    except ActivityUnavailableError as exc:
        _LOG.warning(
            "documents: reminder_activity_error kind=%s code=%s retryable=%s",
            event["kind"],
            exc.code,
            exc.retryable,
        )
        return False, False, exc.retryable

    store.record_reminder_receipts(
        doc_id,
        document_version=version,
        emitted_threshold=threshold,
        event_external_id=str(event["external_id"]),
        emitted_at=occurred_at,
        skipped_thresholds=skipped_thresholds,
    )
    return True, not receipt.created, False


@dataclass(slots=True)
class _ScanProgress:
    """Mutable counters accumulated across batches during one scan pass."""

    scanned: int = 0
    emitted_expiry: int = 0
    emitted_failed: int = 0
    emitted_tax: int = 0
    duplicate_accepted: int = 0
    skipped_thresholds: int = 0
    activity_errors: int = 0
    interrupted: bool = False

    def to_result(self) -> ReminderScanResult:
        return ReminderScanResult(
            scanned=self.scanned,
            emitted_expiry=self.emitted_expiry,
            emitted_failed=self.emitted_failed,
            duplicate_accepted=self.duplicate_accepted,
            skipped_thresholds=self.skipped_thresholds,
            activity_errors=self.activity_errors,
            interrupted=self.interrupted,
            emitted_tax=self.emitted_tax,
        )


def _is_stopped(stop_event: threading.Event | None) -> bool:
    return stop_event is not None and stop_event.is_set()


def _emit_failure_if_needed(
    store: DocumentStore,
    client: ActivityIngestClient,
    candidate: ReminderCandidate,
    *,
    occurred_at: str,
    progress: _ScanProgress,
) -> bool:
    """Emit a failure event when eligible; return True to abort scan early."""
    if not needs_failure_event(candidate):
        return False
    failed_event = build_document_failed_event(
        document_id=candidate.document_id,
        document_version=candidate.version,
        reason=candidate.last_error_code,
        occurred_at=occurred_at,
    )
    accepted, duplicate, abort = _emit_one(
        store,
        client,
        doc_id=candidate.document_id,
        version=candidate.version,
        threshold="failed",
        event=failed_event,
        occurred_at=occurred_at,
    )
    if accepted:
        progress.emitted_failed += 1
        progress.duplicate_accepted += int(duplicate)
        return False
    progress.activity_errors += 1
    return abort


def _emit_expiry_if_needed(
    store: DocumentStore,
    client: ActivityIngestClient,
    candidate: ReminderCandidate,
    *,
    ref_date: date,
    occurred_at: str,
    progress: _ScanProgress,
) -> bool:
    """Emit the nearest unsent expiry threshold when due; return True to abort early."""
    decision = select_expiry_threshold(
        candidate.category,
        candidate.expiry_date,
        reference_date=ref_date,
        existing_receipts=candidate.receipts,
        category_confirmed=candidate.category_confirmed,
        expiry_date_confirmed=candidate.expiry_date_confirmed,
        reminders_enabled=candidate.reminders_enabled,
    )
    if decision is None:
        return False
    assert candidate.category is not None
    assert candidate.expiry_date is not None
    expiry_event = build_expiry_due_event(
        document_id=candidate.document_id,
        document_version=candidate.version,
        category=candidate.category,
        expiry_date=candidate.expiry_date,
        threshold=decision.threshold,
        occurred_at=occurred_at,
    )
    accepted, duplicate, abort = _emit_one(
        store,
        client,
        doc_id=candidate.document_id,
        version=candidate.version,
        threshold=decision.threshold,
        event=expiry_event,
        occurred_at=occurred_at,
        skipped_thresholds=decision.skipped_thresholds,
    )
    if accepted:
        progress.emitted_expiry += 1
        progress.skipped_thresholds += len(decision.skipped_thresholds)
        progress.duplicate_accepted += int(duplicate)
        return False
    progress.activity_errors += 1
    return abort


def _process_candidate(
    store: DocumentStore,
    client: ActivityIngestClient,
    candidate: ReminderCandidate,
    *,
    ref_date: date,
    occurred_at: str,
    stop_event: threading.Event | None,
    progress: _ScanProgress,
) -> bool:
    """Evaluate one candidate for failure and expiry events; return True to stop scan."""
    if _is_stopped(stop_event):
        progress.interrupted = True
        return True
    progress.scanned += 1
    if _emit_failure_if_needed(
        store, client, candidate, occurred_at=occurred_at, progress=progress
    ):
        return True
    if _is_stopped(stop_event):
        progress.interrupted = True
        return True
    return _emit_expiry_if_needed(
        store,
        client,
        candidate,
        ref_date=ref_date,
        occurred_at=occurred_at,
        progress=progress,
    )


def _process_candidate_batch(
    store: DocumentStore,
    client: ActivityIngestClient,
    batch: tuple[ReminderCandidate, ...],
    *,
    ref_date: date,
    occurred_at: str,
    stop_event: threading.Event | None,
    progress: _ScanProgress,
) -> bool:
    """Process one batch of candidates; return True when interrupted or aborted."""
    for candidate in batch:
        if _process_candidate(
            store,
            client,
            candidate,
            ref_date=ref_date,
            occurred_at=occurred_at,
            stop_event=stop_event,
            progress=progress,
        ):
            return True
    return False


def scan_tax_packet_due(
    store: DocumentStore,
    *,
    activity_client: ActivityIngestClient | None = None,
    now: datetime | None = None,
    reference_date: date | None = None,
) -> TaxReminderScanResult:
    """Emit one idempotent prior-year `tax:<year>` event on/after Feb 1 when docs exist.

    Follows the exact R5 receipt/activity policy: posts content-free scalar counts
    over loopback, commits the durable `tax_reminder_receipts` row only after
    activity accepts created-or-duplicate, and leaves the receipt uncommitted on
    activity outage so the next hourly or startup catch-up scan retries cleanly.
    """
    effective_now, occurred_at = _format_utc_timestamp(now)
    ref_date = _resolve_reference_date(effective_now, reference_date)
    store.require_ready()
    prior_year = target_prior_tax_year(ref_date)
    if prior_year is None:
        return TaxReminderScanResult()
    if store.has_tax_reminder_receipt(prior_year):
        return TaxReminderScanResult(tax_year=prior_year, already_recorded=True)

    counts = count_tax_year_buckets(store, prior_year)
    if counts.total == 0:
        return TaxReminderScanResult(tax_year=prior_year)

    event = build_tax_packet_due_event(
        tax_year=prior_year,
        included_count=counts.included,
        needs_review_count=counts.needs_review,
        unassigned_count=counts.unassigned,
        occurred_at=occurred_at,
    )
    client = (
        activity_client if activity_client is not None else default_activity_client()
    )
    try:
        receipt = _deliver_event(client, event)
    except ActivityUnavailableError as exc:
        _LOG.warning(
            "documents: reminder_activity_error kind=%s code=%s retryable=%s",
            EVENT_KIND_TAX_PACKET_DUE,
            exc.code,
            exc.retryable,
        )
        return TaxReminderScanResult(tax_year=prior_year, activity_error=True)

    store.record_tax_reminder_receipt(
        prior_year,
        event_external_id=str(event["external_id"]),
        emitted_at=occurred_at,
    )
    return TaxReminderScanResult(
        tax_year=prior_year,
        emitted=True,
        duplicate_accepted=not receipt.created,
    )


def _emit_tax_packet_if_due(
    store: DocumentStore,
    client: ActivityIngestClient,
    *,
    effective_now: datetime,
    ref_date: date,
    stop_event: threading.Event | None,
    progress: _ScanProgress,
) -> None:
    if _is_stopped(stop_event):
        progress.interrupted = True
        return
    if target_prior_tax_year(ref_date) is None:
        return
    tax_result = scan_tax_packet_due(
        store,
        activity_client=client,
        now=effective_now,
        reference_date=ref_date,
    )
    if tax_result.emitted:
        progress.emitted_tax += 1
        progress.duplicate_accepted += int(tax_result.duplicate_accepted)
    elif tax_result.activity_error:
        progress.activity_errors += 1


def _scan_document_candidates(
    store: DocumentStore,
    client: ActivityIngestClient,
    *,
    ref_date: date,
    occurred_at: str,
    stop_event: threading.Event | None,
    progress: _ScanProgress,
) -> bool:
    """Scan active non-processing documents in batches; return True if aborted early."""
    after_id = ""
    while True:
        if _is_stopped(stop_event):
            progress.interrupted = True
            return True
        batch = store.list_reminder_candidates(
            after_id=after_id, limit=_SCAN_BATCH_SIZE
        )
        if not batch:
            return False
        if _process_candidate_batch(
            store,
            client,
            batch,
            ref_date=ref_date,
            occurred_at=occurred_at,
            stop_event=stop_event,
            progress=progress,
        ):
            return True
        after_id = batch[-1].document_id
        if len(batch) < _SCAN_BATCH_SIZE:
            return False


def scan_reminders(
    store: DocumentStore,
    *,
    activity_client: ActivityIngestClient | None = None,
    now: datetime | None = None,
    reference_date: date | None = None,
    stop_event: threading.Event | None = None,
) -> ReminderScanResult:
    """Scan active non-processing documents and emit due failure/expiry/tax events.

    Idempotent across restarts and hourly schedules. Commits receipts only after
    the activity service accepts each event (created or duplicate). On activity
    outage, leaves receipts uncommitted so the next scan retries cleanly.
    """
    effective_now, occurred_at = _format_utc_timestamp(now)
    ref_date = _resolve_reference_date(effective_now, reference_date)
    client = (
        activity_client if activity_client is not None else default_activity_client()
    )
    progress = _ScanProgress()
    aborted = _scan_document_candidates(
        store,
        client,
        ref_date=ref_date,
        occurred_at=occurred_at,
        stop_event=stop_event,
        progress=progress,
    )
    if not aborted:
        _emit_tax_packet_if_due(
            store,
            client,
            effective_now=effective_now,
            ref_date=ref_date,
            stop_event=stop_event,
            progress=progress,
        )

    result = progress.to_result()
    if result.emitted_total or result.activity_errors:
        _LOG.info(
            "documents: reminder_scan_complete scanned=%d emitted_expiry=%d "
            "emitted_failed=%d emitted_tax=%d skipped=%d errors=%d",
            result.scanned,
            result.emitted_expiry,
            result.emitted_failed,
            result.emitted_tax,
            result.skipped_thresholds,
            result.activity_errors,
        )
    return result


def _open_ready_default_store() -> DocumentStore | None:
    db_state = inspect_db_state(default_db_path())
    if db_state.corrupted:
        raise VaultCorruptionError()
    if (
        not db_state.exists
        or not db_state.schema_present
        or not db_state.recovery_acknowledged
    ):
        _LOG.info("documents: scheduled_job_skipped readiness=setup_required")
        return None
    store = DocumentStore()
    store.initialize()
    return store


def run_scheduled_scan(
    *,
    store: DocumentStore | None = None,
    activity_client: ActivityIngestClient | None = None,
    now: datetime | None = None,
    reference_date: date | None = None,
) -> ReminderScanResult | None:
    """Hourly schedule target: scan documents for due expiry/failure activity events.

    Returns cleanly when the vault is uninitialized/locked (`setup_required` or
    `key_unavailable`) or when activity is transiently unavailable (represented
    in `ReminderScanResult.activity_errors`). Unexpected vault, database, and
    programming errors propagate so the scheduler records a failed run.
    """
    if not _SCHEDULED_LOCK.acquire(blocking=False):
        _LOG.info("documents: reminder_scan_skipped reason=already_running")
        return None
    try:
        active_store = store if store is not None else _open_ready_default_store()
        if active_store is None:
            return None
        return scan_reminders(
            active_store,
            activity_client=activity_client,
            now=now,
            reference_date=reference_date,
        )
    except VaultNotReadyError as exc:
        _LOG.info("documents: reminder_scan_skipped readiness=%s", exc.code)
        return None
    except VaultError as exc:
        _LOG.warning("documents: reminder_scan_error code=%s", exc.code)
        raise
    except Exception as exc:
        _LOG.warning("documents: reminder_scan_error error_type=%s", type(exc).__name__)
        raise
    finally:
        _SCHEDULED_LOCK.release()


def run_scheduled_trash_purge(
    *,
    store: DocumentStore | None = None,
    now: datetime | None = None,
) -> ExpiredTrashPurgeResult | None:
    """Daily schedule target: purge trashed documents at or past the 30-day cutoff.

    Returns cleanly when the vault is uninitialized/locked (`setup_required` or
    `key_unavailable`). Unexpected vault, database, and programming errors
    propagate so the scheduler records a failed run.
    """
    try:
        active_store = store if store is not None else _open_ready_default_store()
        if active_store is None:
            return None
        purged_ids: list[str] = []
        last_result: ExpiredTrashPurgeResult | None = None
        for _ in range(_MAX_PURGE_PASSES):
            batch = active_store.purge_expired_trash(now=now)
            purged_ids.extend(batch.purged_ids)
            last_result = batch
            if not batch.has_more:
                break
        if last_result is None:
            return None
        return ExpiredTrashPurgeResult(
            purged_ids=tuple(purged_ids),
            purged_count=len(purged_ids),
            cutoff_at=last_result.cutoff_at,
            has_more=last_result.has_more,
        )
    except VaultNotReadyError as exc:
        _LOG.info("documents: trash_purge_skipped readiness=%s", exc.code)
        return None
    except VaultError as exc:
        _LOG.warning("documents: trash_purge_error code=%s", exc.code)
        raise
    except Exception as exc:
        _LOG.warning("documents: trash_purge_error error_type=%s", type(exc).__name__)
        raise


def validate_catch_up_params(attempts: int, retry_seconds: float) -> tuple[int, float]:
    """Validate startup catch-up retry bounds eagerly."""
    if type(attempts) is not int or attempts < 1:
        raise ValueError("attempts must be a positive integer")
    if (
        type(retry_seconds) not in (int, float)
        or not math.isfinite(float(retry_seconds))
        or float(retry_seconds) < 0.0
    ):
        raise ValueError("retry_seconds must be a finite non-negative number")
    return attempts, float(retry_seconds)


def _run_catch_up_scan_once(
    store: DocumentStore,
    stop: asyncio.Event,
    cancel_flag: threading.Event,
    *,
    activity_client: ActivityIngestClient | None,
    now: datetime | None,
    reference_date: date | None,
) -> ReminderScanResult | None:
    if stop.is_set() or cancel_flag.is_set():
        return None
    if not _SCHEDULED_LOCK.acquire(blocking=False):
        return None
    try:
        return scan_reminders(
            store,
            activity_client=activity_client,
            now=now,
            reference_date=reference_date,
            stop_event=cancel_flag,
        )
    finally:
        _SCHEDULED_LOCK.release()


async def _run_catch_up_attempt(
    store: DocumentStore,
    stop: asyncio.Event,
    cancel_flag: threading.Event,
    *,
    activity_client: ActivityIngestClient | None,
    now: datetime | None,
    reference_date: date | None,
) -> tuple[bool, ReminderScanResult | None]:
    """Run one catch-up attempt; return `(done, result)` where `done` stops retries."""
    try:
        result = await asyncio.to_thread(
            _run_catch_up_scan_once,
            store,
            stop,
            cancel_flag,
            activity_client=activity_client,
            now=now,
            reference_date=reference_date,
        )
    except asyncio.CancelledError:
        cancel_flag.set()
        raise
    except VaultNotReadyError as exc:
        _LOG.info("documents: startup_catch_up_skipped readiness=%s", exc.code)
        return True, None
    except VaultError as exc:
        _LOG.warning("documents: startup_catch_up_error code=%s", exc.code)
        return True, None
    except Exception as exc:  # noqa: BLE001 - keep service healthy on catch-up error
        _LOG.warning(
            "documents: startup_catch_up_error error_type=%s",
            type(exc).__name__,
        )
        return False, None
    if result is not None and (result.activity_errors == 0 or result.interrupted):
        return True, result
    return False, result


async def _wait_for_catch_up_retry(
    stop: asyncio.Event,
    cancel_flag: threading.Event,
    retry_seconds: float,
) -> bool:
    """Wait up to `retry_seconds` for `stop`; return True if shutdown was signaled."""
    try:
        await asyncio.wait_for(stop.wait(), retry_seconds)
    except TimeoutError:
        return False
    cancel_flag.set()
    return True


async def startup_catch_up(
    store: DocumentStore,
    stop: asyncio.Event,
    *,
    thread_stop: threading.Event | None = None,
    activity_client: ActivityIngestClient | None = None,
    attempts: int = DEFAULT_CATCH_UP_ATTEMPTS,
    retry_seconds: float = DEFAULT_CATCH_UP_RETRY_SECONDS,
    now: datetime | None = None,
    reference_date: date | None = None,
) -> ReminderScanResult | None:
    """Startup catch-up: run the nearest-threshold scan, retrying while activity boots."""
    validated_attempts, validated_retry_seconds = validate_catch_up_params(
        attempts, retry_seconds
    )
    cancel_flag = thread_stop if thread_stop is not None else threading.Event()
    last_result: ReminderScanResult | None = None

    for attempt in range(validated_attempts):
        if stop.is_set() or cancel_flag.is_set():
            cancel_flag.set()
            return last_result
        done, result = await _run_catch_up_attempt(
            store,
            stop,
            cancel_flag,
            activity_client=activity_client,
            now=now,
            reference_date=reference_date,
        )
        if done:
            return result
        if result is not None:
            last_result = result
        if attempt + 1 >= validated_attempts:
            return last_result
        if await _wait_for_catch_up_retry(stop, cancel_flag, validated_retry_seconds):
            return last_result

    return last_result


__all__ = [
    "ACTIVITY_SOURCE",
    "DEFAULT_ACTIVITY_TIMEOUT_SECONDS",
    "DEFAULT_CATCH_UP_ATTEMPTS",
    "DEFAULT_CATCH_UP_RETRY_SECONDS",
    "EVENT_KIND_DOCUMENT_FAILED",
    "EVENT_KIND_EXPIRY_DUE",
    "EVENT_KIND_TAX_PACKET_DUE",
    "EXPIRY_POLICY_BY_CATEGORY",
    "IDENTITY_LEASE_THRESHOLDS",
    "MAX_ACTIVITY_RESPONSE_BYTES",
    "REMINDER_EXPIRY_THRESHOLDS",
    "TAX_REMINDER_DAY",
    "TAX_REMINDER_MONTH",
    "TITLE_DOCUMENT_FAILED",
    "TITLE_EXPIRY_DUE",
    "TITLE_TAX_PACKET_DUE",
    "WARRANTY_INSURANCE_THRESHOLDS",
    "ActivityIngestClient",
    "ActivityIngestReceipt",
    "ActivityUnavailableError",
    "ExpiryDecision",
    "LoopbackActivityClient",
    "ReminderScanResult",
    "TaxReminderScanResult",
    "ThresholdSpec",
    "build_document_failed_event",
    "build_expiry_due_event",
    "build_tax_packet_due_event",
    "default_activity_client",
    "needs_failure_event",
    "normalize_failure_reason",
    "run_scheduled_scan",
    "run_scheduled_trash_purge",
    "scan_reminders",
    "scan_tax_packet_due",
    "select_expiry_threshold",
    "startup_catch_up",
    "validate_catch_up_params",
]
