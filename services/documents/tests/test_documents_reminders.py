"""Focused table, lifecycle, privacy, and upgrade tests for NM-268 R5 reminders.

Runs strictly offline with synthetic fixtures, isolated SQLite databases, in-memory
test keys, ASGI activity clients, and ephemeral loopback-only test servers. Never
touches live data, Keychain, network, or deployment state.
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Mapping
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from nm_core.db import DatabaseBusy
from nm_core.db import connect as nm_connect
from nm_core.manifest import Manifest, load_manifest
from nm_core.redaction import redact_secrets
from nm_core.runs import Runs
from nm_core.scheduler import _resolve as resolve_schedule_target
from nm_core.scheduler import run_scheduler
from nm_svc_activity import store as activity_store
from nm_svc_activity.app import app as activity_app
from nm_svc_agent import automations, watch_runner, watchers
from nm_svc_agent.main_service import MainThreadService
from nm_svc_agent.main_thread import MainThread
from nm_svc_documents import reminders as documents_reminders
from nm_svc_documents import store as documents_store_module
from nm_svc_documents.app import create_app
from nm_svc_documents.errors import (
    PROCESSING_ERROR_CODES,
    VaultCorruptionError,
    VaultNotReadyError,
)
from nm_svc_documents.keys import InMemoryKeyAdapter
from nm_svc_documents.models import TRASH_RETENTION_DAYS, purge_confirmation_token
from nm_svc_documents.reminders import (
    ACTIVITY_SOURCE,
    EVENT_KIND_DOCUMENT_FAILED,
    EVENT_KIND_EXPIRY_DUE,
    EVENT_KIND_TAX_PACKET_DUE,
    EXPIRY_POLICY_BY_CATEGORY,
    TITLE_DOCUMENT_FAILED,
    TITLE_EXPIRY_DUE,
    TITLE_TAX_PACKET_DUE,
    ActivityIngestReceipt,
    ActivityUnavailableError,
    ExpiryDecision,
    LoopbackActivityClient,
    build_document_failed_event,
    build_expiry_due_event,
    build_tax_packet_due_event,
    run_scheduled_scan,
    run_scheduled_trash_purge,
    scan_reminders,
    select_expiry_threshold,
    startup_catch_up,
)
from nm_svc_documents.rules import EXPIRY_CATEGORIES
from nm_svc_documents.store import DocumentStore, inspect_db_state

PDF_BYTES = b"%PDF-1.4\n% SYNTHETIC-R5-REMINDER-FIXTURE\n%%EOF\n"
BASE_NOW = datetime(2027, 1, 10, 14, 0, 0, tzinfo=UTC)
BASE_DATE = date(2027, 1, 10)

# Synthetic privacy canaries that must never appear in events, receipts, hits, or logs.
CANARY_TITLE = "CANARY-DISPLAY-NAME-8841"
CANARY_FILENAME = "canary_secret_passport_7729.pdf"
CANARY_TAG = "canary-private-tag-5593"
CANARY_OCR = "CANARY-OCR-BODY-TEXT-9914 PASSPORT NUMBER Z999888777"
CANARY_SOURCE_REF = "imsg-canary-source-ref-3317"
CANARY_KEY_SEED = b"CANARY-MASTER-KEY-SEED-6624-DO-NOT-LEAK"

ALL_CANARIES = (
    CANARY_TITLE,
    CANARY_FILENAME,
    CANARY_TAG,
    CANARY_OCR,
    "Z999888777",
    CANARY_SOURCE_REF,
    CANARY_KEY_SEED.decode("ascii"),
)

# Exact pre-R5 reminder_receipts DDL from S1/R1/R2 (no status column, NOT NULL activity fields).
PRE_R5_REMINDER_RECEIPTS_DDL = """
    CREATE TABLE reminder_receipts (
        document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        document_version INTEGER NOT NULL CHECK (document_version >= 1),
        threshold TEXT NOT NULL,
        event_external_id TEXT NOT NULL UNIQUE,
        emitted_at TEXT NOT NULL,
        PRIMARY KEY (document_id, document_version, threshold)
    )
"""


def _make_ready_store(
    tmp_path: Path,
    seed: bytes = b"r5-test-key-seed",
    name: str = "documents.db",
) -> tuple[DocumentStore, InMemoryKeyAdapter, Path]:
    db_path = tmp_path / name
    adapter = InMemoryKeyAdapter.from_seed(seed)
    store = DocumentStore(key_adapter=adapter, db_path=db_path)
    store.initialize()
    store.acknowledge_recovery()
    return store, adapter, db_path


def _seed_document(
    store: DocumentStore,
    *,
    state: str = "ready",
    review_state: str = "none",
    category: str | None = "passport",
    expiry_date: str | None = None,
    category_confirmed: bool = True,
    expiry_confirmed: bool = True,
    reminders_enabled: bool = True,
    last_error_code: str | None = None,
    display_name: str = "Synthetic Doc",
    original_filename: str = "synthetic.pdf",
    tags: list[str] | None = None,
    text: str | None = "synthetic ocr text",
    source_ref: str | None = None,
):
    metadata: dict[str, Any] = {
        "display_name": display_name,
        "original_filename": original_filename,
        "category": category,
        "expiry_date": expiry_date,
        "tags": tags if tags is not None else [],
        "reminders_enabled": reminders_enabled,
        "confirmations": {
            "category": category_confirmed,
            "issue_date": False,
            "expiry_date": expiry_confirmed,
            "tax_year": False,
        },
        "needs_review": review_state == "pending",
    }
    ingested = store.ingest(
        PDF_BYTES,
        mime="application/pdf",
        source_kind="web",
        source_ref=source_ref,
        metadata=metadata,
    )
    if state == "processing":
        return store.get_summary(ingested.id)
    if state == "failed":
        if review_state == "pending" and last_error_code in {
            "corrupt_pdf",
            "password_protected_pdf",
            "corrupt_image",
            "unsupported_mime",
            "file_too_large",
            "page_limit_exceeded",
            "image_dimensions_exceeded",
        }:
            claim = store.claim_next_job()
            assert claim is not None and claim.document_id == ingested.id
            finished = store.fail_job(
                ingested.id,
                expected_version=claim.document_version,
                expected_attempts=claim.attempts,
                error_code=last_error_code,
            )
            return finished.document
        return store.update_content(
            ingested.id,
            expected_version=ingested.version,
            metadata=metadata,
            text=None,
            state="failed",
            review_state=review_state,  # type: ignore[arg-type]
            last_error_code=last_error_code,
        )
    claim = store.claim_next_job()
    assert claim is not None and claim.document_id == ingested.id
    finished = store.complete_job(
        ingested.id,
        expected_version=claim.document_version,
        expected_attempts=claim.attempts,
        metadata=metadata,
        text=text or "",
        state=state,  # type: ignore[arg-type]
        review_state=review_state,  # type: ignore[arg-type]
    )
    return finished.document


class FakeActivityClient:
    """In-memory activity ingest fake with exact (source, external_id) dedupe."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._events: dict[tuple[str, str], tuple[int, dict[str, Any]]] = {}
        self._next_id = 1
        self.fail_next: list[Exception | Any] = []

    def ingest(self, event: Mapping[str, Any]) -> ActivityIngestReceipt:
        payload = dict(event)
        self.calls.append(payload)
        if self.fail_next:
            outcome = self.fail_next.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        key = (str(payload["source"]), str(payload["external_id"]))
        if key in self._events:
            return ActivityIngestReceipt(event_id=self._events[key][0], created=False)
        event_id = self._next_id
        self._next_id += 1
        self._events[key] = (event_id, payload)
        return ActivityIngestReceipt(event_id=event_id, created=True)

    @property
    def stored(self) -> list[dict[str, Any]]:
        return [item[1] for item in self._events.values()]


class ASGIActivityClient:
    """Real `nm_svc_activity.app` client over in-process ASGI (zero network)."""

    def __init__(self, client: TestClient) -> None:
        self._client = client
        self.calls: list[dict[str, Any]] = []

    def ingest(self, event: Mapping[str, Any]) -> ActivityIngestReceipt:
        payload = dict(event)
        self.calls.append(payload)
        resp = self._client.post("/activity/api/events", json=payload)
        if not 200 <= resp.status_code < 300:
            raise ActivityUnavailableError(
                "activity_http_error",
                retryable=resp.status_code >= 500 or resp.status_code == 429,
            )
        body = resp.json()
        return ActivityIngestReceipt(event_id=body["id"], created=body["created"])


# ---------------------------------------------------------------------------
# 1. Table tests: exact expiry policy boundaries across all categories
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "category", ["identity", "passport", "driver_licence", "lease"]
)
@pytest.mark.parametrize(
    ("days_until", "expected_threshold", "expected_skipped"),
    [
        (365, None, ()),
        (181, None, ()),
        (180, "180d", ()),
        (91, "180d", ()),
        (90, "90d", ("180d",)),
        (31, "90d", ("180d",)),
        (30, "30d", ("180d", "90d")),
        (20, "30d", ("180d", "90d")),
        (8, "30d", ("180d", "90d")),
        (7, "7d", ("180d", "90d", "30d")),
        (1, "7d", ("180d", "90d", "30d")),
        (0, "expired", ("180d", "90d", "30d", "7d")),
        (-1, "expired", ("180d", "90d", "30d", "7d")),
        (-365, "expired", ("180d", "90d", "30d", "7d")),
    ],
)
def test_identity_and_lease_exact_expiry_boundaries(
    category: str,
    days_until: int,
    expected_threshold: str | None,
    expected_skipped: tuple[str, ...],
):
    expiry = (BASE_DATE + timedelta(days=days_until)).isoformat()
    decision = select_expiry_threshold(
        category,
        expiry,
        reference_date=BASE_DATE,
        existing_receipts={},
    )
    if expected_threshold is None:
        assert decision is None
    else:
        assert decision == ExpiryDecision(
            threshold=expected_threshold,
            skipped_thresholds=expected_skipped,
        )


@pytest.mark.parametrize("category", ["warranty", "insurance"])
@pytest.mark.parametrize(
    ("days_until", "expected_threshold", "expected_skipped"),
    [
        (180, None, ()),
        (90, None, ()),
        (31, None, ()),
        (30, "30d", ()),
        (20, "30d", ()),
        (8, "30d", ()),
        (7, "7d", ("30d",)),
        (1, "7d", ("30d",)),
        (0, "expired", ("30d", "7d")),
        (-1, "expired", ("30d", "7d")),
        (-100, "expired", ("30d", "7d")),
    ],
)
def test_warranty_and_insurance_exact_expiry_boundaries(
    category: str,
    days_until: int,
    expected_threshold: str | None,
    expected_skipped: tuple[str, ...],
):
    expiry = (BASE_DATE + timedelta(days=days_until)).isoformat()
    decision = select_expiry_threshold(
        category,
        expiry,
        reference_date=BASE_DATE,
        existing_receipts={},
    )
    if expected_threshold is None:
        assert decision is None
    else:
        assert decision == ExpiryDecision(
            threshold=expected_threshold,
            skipped_thresholds=expected_skipped,
        )


@pytest.mark.parametrize("category", ["tax_receipt", "other", None])
@pytest.mark.parametrize("days_until", [180, 30, 7, 0, -5])
def test_non_expiry_categories_never_emit_expiry_threshold(
    category: str | None, days_until: int
):
    expiry = (BASE_DATE + timedelta(days=days_until)).isoformat()
    assert (
        select_expiry_threshold(
            category,
            expiry,
            reference_date=BASE_DATE,
            existing_receipts={},
        )
        is None
    )


def test_expiry_policy_covers_exact_shipped_expiry_categories():
    assert frozenset(EXPIRY_POLICY_BY_CATEGORY) == EXPIRY_CATEGORIES


def test_closer_recorded_threshold_prevents_emitting_older_threshold():
    # If 7d is already recorded, evaluating at 20d must never emit the older 30d.
    assert (
        select_expiry_threshold(
            "passport",
            (BASE_DATE + timedelta(days=20)).isoformat(),
            reference_date=BASE_DATE,
            existing_receipts={"7d": "emitted"},
        )
        is None
    )


def test_empty_metadata_failed_document_emits_fixed_document_failed_event(
    tmp_path: Path,
):
    store, _, _ = _make_ready_store(tmp_path)
    ingested = store.ingest(PDF_BYTES, mime="application/pdf", source_kind="web")
    claim = store.claim_next_job()
    assert claim is not None and claim.document_id == ingested.id
    failed = store.fail_job(
        ingested.id,
        expected_version=claim.document_version,
        expected_attempts=claim.attempts,
        error_code="corrupt_pdf",
    )
    activity = FakeActivityClient()
    res = scan_reminders(store, activity_client=activity, now=BASE_NOW)
    assert res.emitted_failed == 1
    assert res.emitted_expiry == 0
    assert activity.stored == [
        {
            "source": ACTIVITY_SOURCE,
            "kind": EVENT_KIND_DOCUMENT_FAILED,
            "title": TITLE_DOCUMENT_FAILED,
            "occurred_at": "2027-01-10T14:00:00.000000Z",
            "external_id": f"failed:{failed.document.id}:{failed.document.version}",
            "extra": {
                "document_id": failed.document.id,
                "reason": "corrupt_pdf",
            },
        }
    ]


# ---------------------------------------------------------------------------
# 2. Late scan at 20d, progression through 7d/expired, and restart catch-up
# ---------------------------------------------------------------------------


def test_late_at_20_days_emits_30d_skips_older_then_progresses_to_7d_and_expired(
    tmp_path: Path,
):
    store, _, _ = _make_ready_store(tmp_path)
    expiry_date = date(2027, 1, 30)
    doc = _seed_document(
        store,
        category="passport",
        expiry_date=expiry_date.isoformat(),
    )
    activity = FakeActivityClient()

    # Added late at 20 days before expiry -> emit 30d once, skip 180d and 90d.
    at_20d = datetime(2027, 1, 10, 12, 0, 0, tzinfo=UTC)
    res1 = scan_reminders(store, activity_client=activity, now=at_20d)
    assert res1.emitted_expiry == 1
    assert res1.skipped_thresholds == 2
    assert res1.activity_errors == 0
    assert [e["external_id"] for e in activity.stored] == [
        f"expiry:{doc.id}:{doc.version}:30d"
    ]
    receipts_20d = {r.threshold: r for r in store.list_reminder_receipts(doc.id)}
    assert set(receipts_20d) == {"180d", "90d", "30d"}
    assert receipts_20d["30d"].status == "emitted"
    assert receipts_20d["30d"].event_external_id == f"expiry:{doc.id}:{doc.version}:30d"
    assert receipts_20d["30d"].emitted_at == "2027-01-10T12:00:00.000000Z"
    for skipped_name in ("180d", "90d"):
        assert receipts_20d[skipped_name].status == "skipped"
        assert receipts_20d[skipped_name].event_external_id is None
        assert receipts_20d[skipped_name].emitted_at is None

    # Repeat scan an hour later at 20 days -> no-op, zero activity calls.
    calls_before = len(activity.calls)
    res_repeat = scan_reminders(
        store, activity_client=activity, now=at_20d + timedelta(hours=1)
    )
    assert res_repeat.emitted_total == 0
    assert len(activity.calls) == calls_before

    # At 8 days -> still inside 30d window -> no-op.
    res_8d = scan_reminders(
        store, activity_client=activity, now=datetime(2027, 1, 22, 9, 0, tzinfo=UTC)
    )
    assert res_8d.emitted_total == 0

    # At 7 days -> emits 7d once, preserves 180d/90d skipped and 30d emitted.
    res_7d = scan_reminders(
        store, activity_client=activity, now=datetime(2027, 1, 23, 9, 0, tzinfo=UTC)
    )
    assert res_7d.emitted_expiry == 1
    assert res_7d.skipped_thresholds == 0
    assert activity.stored[-1]["external_id"] == f"expiry:{doc.id}:{doc.version}:7d"

    # On expiry day (0 days) -> emits expired once.
    res_0d = scan_reminders(
        store, activity_client=activity, now=datetime(2027, 1, 30, 0, 0, tzinfo=UTC)
    )
    assert res_0d.emitted_expiry == 1
    assert (
        activity.stored[-1]["external_id"] == f"expiry:{doc.id}:{doc.version}:expired"
    )

    # Past expiry (-1 day, -30 days) -> never re-emits.
    calls_after_expired = len(activity.calls)
    for late_days in (1, 30):
        res_late = scan_reminders(
            store,
            activity_client=activity,
            now=datetime(2027, 1, 30, 0, 0, tzinfo=UTC) + timedelta(days=late_days),
        )
        assert res_late.emitted_total == 0
    assert len(activity.calls) == calls_after_expired


def test_missed_ticks_catch_up_emits_only_nearest_and_preserves_prior_emitted(
    tmp_path: Path,
):
    store, _, _ = _make_ready_store(tmp_path)
    expiry = date(2027, 7, 1)
    doc = _seed_document(store, category="lease", expiry_date=expiry.isoformat())
    activity = FakeActivityClient()

    # Day 180: 180d emitted normally.
    r1 = scan_reminders(
        store,
        activity_client=activity,
        now=datetime(2027, 1, 2, 12, 0, tzinfo=UTC),
    )
    assert r1.emitted_expiry == 1
    assert activity.stored[-1]["extra"]["threshold"] == "180d"

    # Simulated outage / missed ticks until day 5 before expiry -> emit ONLY 7d,
    # skip 90d and 30d, keep 180d as emitted.
    r2 = scan_reminders(
        store,
        activity_client=activity,
        now=datetime(2027, 6, 26, 12, 0, tzinfo=UTC),
    )
    assert r2.emitted_expiry == 1
    assert r2.skipped_thresholds == 2
    assert [e["extra"]["threshold"] for e in activity.stored] == ["180d", "7d"]

    receipts = {r.threshold: r for r in store.list_reminder_receipts(doc.id)}
    assert receipts["180d"].status == "emitted"
    assert receipts["90d"].status == "skipped"
    assert receipts["90d"].event_external_id is None
    assert receipts["30d"].status == "skipped"
    assert receipts["30d"].event_external_id is None
    assert receipts["7d"].status == "emitted"


def test_startup_catch_up_retries_while_activity_starts_and_app_lifespan_wires_it(
    tmp_path: Path,
):
    store, adapter, db_path = _make_ready_store(tmp_path)
    expiry = (datetime.now(UTC).date() + timedelta(days=5)).isoformat()
    doc = _seed_document(store, category="insurance", expiry_date=expiry)
    failed_doc = _seed_document(
        store,
        state="failed",
        review_state="pending",
        category=None,
        expiry_date=None,
        category_confirmed=False,
        expiry_confirmed=False,
        last_error_code="corrupt_pdf",
    )

    activity = FakeActivityClient()
    activity.fail_next.append(ActivityUnavailableError("activity_unreachable"))

    app = create_app(
        key_adapter=adapter,
        db_path=db_path,
        activity_client=activity,
        reminder_catch_up_attempts=3,
        reminder_catch_up_retry_seconds=0.01,
        poll_interval_seconds=60.0,
    )
    with TestClient(app):
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if len(activity.stored) == 2:
                break
            time.sleep(0.01)
        assert len(activity.stored) == 2

    kinds = {e["kind"]: e for e in activity.stored}
    assert set(kinds) == {EVENT_KIND_EXPIRY_DUE, EVENT_KIND_DOCUMENT_FAILED}
    assert kinds[EVENT_KIND_EXPIRY_DUE]["external_id"] == (
        f"expiry:{doc.id}:{doc.version}:7d"
    )
    assert kinds[EVENT_KIND_DOCUMENT_FAILED]["external_id"] == (
        f"failed:{failed_doc.id}:{failed_doc.version}"
    )

    # Second startup with same DB is idempotent: zero new activity posts.
    calls_before = len(activity.calls)
    app2 = create_app(
        key_adapter=adapter,
        db_path=db_path,
        activity_client=activity,
        reminder_catch_up_attempts=2,
        reminder_catch_up_retry_seconds=0.01,
        poll_interval_seconds=60.0,
    )
    with TestClient(app2):
        time.sleep(0.05)
    assert len(activity.calls) == calls_before


def test_startup_catch_up_stops_immediately_on_shutdown_event(tmp_path: Path):
    store, _, _ = _make_ready_store(tmp_path)
    _seed_document(
        store,
        category="warranty",
        expiry_date=(BASE_DATE + timedelta(days=3)).isoformat(),
    )
    activity = FakeActivityClient()
    activity.fail_next.append(ActivityUnavailableError("activity_unreachable"))
    stop = asyncio.Event()

    async def run() -> None:
        task = asyncio.create_task(
            startup_catch_up(
                store,
                stop,
                activity_client=activity,
                attempts=5,
                retry_seconds=60.0,
                now=BASE_NOW,
            )
        )
        await asyncio.sleep(0.02)
        stop.set()
        result = await asyncio.wait_for(task, timeout=2.0)
        assert result is not None and result.activity_errors == 1

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. Exclusion table tests (disabled, unconfirmed, trashed, processing, reviewed)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "kwargs", "trash_doc"),
    [
        (
            "reminders_disabled",
            {
                "category": "passport",
                "expiry_date": "2027-01-15",
                "reminders_enabled": False,
            },
            False,
        ),
        (
            "unconfirmed_expiry",
            {
                "category": "passport",
                "expiry_date": "2027-01-15",
                "expiry_confirmed": False,
            },
            False,
        ),
        (
            "unconfirmed_category",
            {
                "category": "passport",
                "expiry_date": "2027-01-15",
                "category_confirmed": False,
            },
            False,
        ),
        (
            "no_expiry_date",
            {"category": "passport", "expiry_date": None},
            False,
        ),
        (
            "tax_receipt_category",
            {"category": "tax_receipt", "expiry_date": None},
            False,
        ),
        (
            "other_category",
            {"category": "other", "expiry_date": None},
            False,
        ),
        (
            "trashed_expiring_document",
            {"category": "lease", "expiry_date": "2027-01-12"},
            True,
        ),
        (
            "processing_document",
            {
                "state": "processing",
                "category": "passport",
                "expiry_date": "2027-01-12",
            },
            False,
        ),
        (
            "trashed_failed_document",
            {
                "state": "failed",
                "review_state": "pending",
                "category": None,
                "expiry_date": None,
                "category_confirmed": False,
                "expiry_confirmed": False,
                "last_error_code": "corrupt_pdf",
            },
            True,
        ),
        (
            "reviewed_failed_document_without_expiry",
            {
                "state": "failed",
                "review_state": "reviewed",
                "category": "other",
                "expiry_date": None,
                "category_confirmed": True,
                "expiry_confirmed": False,
                "last_error_code": "password_protected_pdf",
            },
            False,
        ),
    ],
)
def test_exclusions_emit_nothing_and_commit_no_receipts(
    tmp_path: Path,
    label: str,
    kwargs: dict[str, Any],
    trash_doc: bool,
):
    store, _, _ = _make_ready_store(tmp_path, name=f"{label}.db")
    doc = _seed_document(store, **kwargs)
    if trash_doc:
        store.trash_document(doc.id, expected_version=doc.version)
    activity = FakeActivityClient()
    result = scan_reminders(store, activity_client=activity, now=BASE_NOW)
    assert result.emitted_total == 0, f"{label} unexpectedly emitted an event"
    assert activity.calls == []
    assert store.list_reminder_receipts(doc.id) == ()


def test_reviewed_failed_doc_with_confirmed_expiry_emits_expiry_only(tmp_path: Path):
    store, _, _ = _make_ready_store(tmp_path)
    failed = _seed_document(
        store,
        state="failed",
        review_state="pending",
        category=None,
        expiry_date=None,
        category_confirmed=False,
        expiry_confirmed=False,
        last_error_code="password_protected_pdf",
    )
    # Operator reviews the failed PDF and manually confirms category + expiry date.
    corrected = store.correct_document(
        failed.id,
        expected_version=failed.version,
        correction={"category": "lease", "expiry_date": "2027-01-15"},
    )
    assert corrected.state == "failed" and corrected.review_state == "reviewed"

    activity = FakeActivityClient()
    result = scan_reminders(store, activity_client=activity, now=BASE_NOW)
    assert result.emitted_failed == 0
    assert result.emitted_expiry == 1
    assert [e["kind"] for e in activity.stored] == [EVENT_KIND_EXPIRY_DUE]
    assert activity.stored[0]["external_id"] == (
        f"expiry:{corrected.id}:{corrected.version}:7d"
    )


# ---------------------------------------------------------------------------
# 4. Version changes produce new receipt keys and external IDs
# ---------------------------------------------------------------------------


def test_version_change_produces_new_expiry_and_failure_keys(tmp_path: Path):
    store, _, _ = _make_ready_store(tmp_path)
    doc = _seed_document(store, category="warranty", expiry_date="2027-01-25")
    activity = FakeActivityClient()

    r1 = scan_reminders(store, activity_client=activity, now=BASE_NOW)
    assert r1.emitted_expiry == 1
    assert activity.stored[-1]["external_id"] == f"expiry:{doc.id}:{doc.version}:30d"

    # Operator edits expiry date -> bumps version -> new receipt scope & external id.
    v_next = store.correct_document(
        doc.id,
        expected_version=doc.version,
        correction={"expiry_date": "2027-01-28"},
    )
    assert v_next.version == doc.version + 1
    r2 = scan_reminders(store, activity_client=activity, now=BASE_NOW)
    assert r2.emitted_expiry == 1
    assert activity.stored[-1]["external_id"] == (
        f"expiry:{doc.id}:{v_next.version}:30d"
    )
    assert activity.stored[-1]["extra"]["expiry_date"] == "2027-01-28"

    all_receipts = store.list_reminder_receipts(doc.id)
    assert [(r.document_version, r.threshold, r.status) for r in all_receipts] == [
        (doc.version, "30d", "emitted"),
        (v_next.version, "30d", "emitted"),
    ]

    # Failed doc reprocessed and failing again produces a distinct failed:<id>:<version>.
    fdoc = _seed_document(
        store,
        state="failed",
        review_state="pending",
        category=None,
        expiry_date=None,
        category_confirmed=False,
        expiry_confirmed=False,
        last_error_code="password_protected_pdf",
    )
    rf1 = scan_reminders(store, activity_client=activity, now=BASE_NOW)
    assert rf1.emitted_failed == 1
    assert activity.stored[-1]["external_id"] == f"failed:{fdoc.id}:{fdoc.version}"
    assert activity.stored[-1]["extra"]["reason"] == "password_protected_pdf"

    requeued = store.reprocess_document(fdoc.id, expected_version=fdoc.version)
    claim = store.claim_next_job()
    assert claim is not None and claim.document_id == fdoc.id
    failed_again = store.fail_job(
        fdoc.id,
        expected_version=requeued.document.version,
        expected_attempts=claim.attempts,
        error_code="corrupt_pdf",
    )
    assert failed_again.document.state == "failed"
    rf2 = scan_reminders(store, activity_client=activity, now=BASE_NOW)
    assert rf2.emitted_failed == 1
    assert activity.stored[-1]["external_id"] == (
        f"failed:{fdoc.id}:{failed_again.document.version}"
    )
    assert activity.stored[-1]["extra"]["reason"] == "corrupt_pdf"


# ---------------------------------------------------------------------------
# 5. Activity outage, retry, duplicate acceptance, and loopback client tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "failure",
    [
        OSError("connection refused"),
        ActivityUnavailableError("activity_unreachable", retryable=True),
        ActivityUnavailableError("activity_http_error", retryable=True),
        ActivityUnavailableError("activity_http_error", retryable=False),
        ActivityUnavailableError("activity_invalid_response", retryable=True),
        ActivityUnavailableError("activity_response_too_large", retryable=True),
        "not-a-receipt",
        ActivityIngestReceipt(event_id=0, created=True),
    ],
)
def test_activity_outage_commits_no_receipt_and_next_run_retries(
    tmp_path: Path, failure: Any
):
    store, _, _ = _make_ready_store(tmp_path)
    doc = _seed_document(store, category="passport", expiry_date="2027-01-25")
    activity = FakeActivityClient()
    activity.fail_next.append(failure)

    # First scan hits outage -> zero receipts (neither emitted nor skipped) committed!
    r1 = scan_reminders(store, activity_client=activity, now=BASE_NOW)
    assert r1.emitted_total == 0
    assert r1.activity_errors == 1
    assert store.list_reminder_receipts(doc.id) == ()

    # Next scan after recovery succeeds and commits emitted + skipped atomically.
    r2 = scan_reminders(store, activity_client=activity, now=BASE_NOW)
    assert r2.emitted_expiry == 1
    assert r2.skipped_thresholds == 2
    assert r2.activity_errors == 0
    receipts = {r.threshold: r.status for r in store.list_reminder_receipts(doc.id)}
    assert receipts == {"180d": "skipped", "90d": "skipped", "30d": "emitted"}


def test_duplicate_activity_acceptance_commits_exact_one_receipt(tmp_path: Path):
    store, _, _ = _make_ready_store(tmp_path)
    doc = _seed_document(store, category="driver_licence", expiry_date="2027-01-15")
    activity_store.initialize()

    with closing(TestClient(activity_app)) as client:
        asgi_activity = ASGIActivityClient(client)
        # Pre-insert the exact event in real activity.db to simulate a crash
        # between activity accept and local reminder_receipts commit.
        pre_event = build_expiry_due_event(
            document_id=doc.id,
            document_version=doc.version,
            category="driver_licence",
            expiry_date="2027-01-15",
            threshold="7d",
            occurred_at="2027-01-10T14:00:00.000000Z",
        )
        first_resp = client.post("/activity/api/events", json=pre_event)
        assert first_resp.status_code == 200 and first_resp.json()["created"] is True

        # Now scan_reminders sees duplicate (created=False) and commits exact 1 receipt + skips.
        res = scan_reminders(store, activity_client=asgi_activity, now=BASE_NOW)
        assert res.emitted_expiry == 1
        assert res.duplicate_accepted == 1
        assert res.skipped_thresholds == 3
        assert res.activity_errors == 0

        # Activity stream still has exactly one row; subsequent scan makes zero posts.
        events = client.get(
            "/activity/api/events", params={"source": "documents", "after": 0}
        ).json()["events"]
        assert len(events) == 1
        assert events[0]["external_id"] == pre_event["external_id"]

        calls_before = len(asgi_activity.calls)
        res2 = scan_reminders(store, activity_client=asgi_activity, now=BASE_NOW)
        assert res2.emitted_total == 0
        assert len(asgi_activity.calls) == calls_before


def test_purged_document_during_inflight_activity_call_does_not_fail(tmp_path: Path):
    store, _, _ = _make_ready_store(tmp_path)
    doc = _seed_document(store, category="warranty", expiry_date="2027-01-15")

    class PurgingClient:
        def ingest(self, event: Mapping[str, Any]) -> ActivityIngestReceipt:
            trashed = store.trash_document(doc.id, expected_version=doc.version)
            store.purge_document(
                doc.id,
                expected_version=trashed.version,
                confirmation=purge_confirmation_token(doc.id),
            )
            return ActivityIngestReceipt(event_id=7, created=True)

    res = scan_reminders(store, activity_client=PurgingClient(), now=BASE_NOW)
    assert res.activity_errors == 0
    assert store.list_reminder_receipts(doc.id) == ()


def test_multi_batch_scan_processes_over_64_documents(tmp_path: Path):
    store, _, _ = _make_ready_store(tmp_path)
    for _ in range(70):
        _seed_document(store, category="warranty", expiry_date="2027-01-20")
    activity = FakeActivityClient()
    res = scan_reminders(store, activity_client=activity, now=BASE_NOW)
    assert res.scanned == 70
    assert res.emitted_expiry == 70
    assert len(activity.stored) == 70
    # Second pass emits nothing.
    res2 = scan_reminders(store, activity_client=activity, now=BASE_NOW)
    assert res2.scanned == 70
    assert res2.emitted_total == 0


def test_loopback_activity_client_handles_created_duplicate_and_errors(tmp_path: Path):
    responses: list[tuple[int, bytes]] = [
        (200, json.dumps({"id": 11, "created": True}).encode()),
        (200, json.dumps({"id": 11, "created": False}).encode()),
        (503, b'{"detail":"down"}'),
        (422, b'{"detail":"bad"}'),
        (200, b"not-json"),
        (200, json.dumps({"id": 0, "created": True}).encode()),
        (200, b"x" * (65 * 1024)),
    ]
    received_paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            received_paths.append(self.path)
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            status, body = responses.pop(0)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        manifest = Manifest(
            name="activity",
            route="/activity",
            port=port,
            public=False,
            directory=tmp_path,
        )
        client = LoopbackActivityClient(manifest=manifest, timeout_seconds=2.0)
        sample = build_tax_packet_due_event(
            tax_year=2026,
            included_count=4,
            needs_review_count=1,
            unassigned_count=0,
            occurred_at="2027-01-10T14:00:00.000000Z",
        )
        assert client.ingest(sample) == ActivityIngestReceipt(event_id=11, created=True)
        assert client.ingest(sample) == ActivityIngestReceipt(
            event_id=11, created=False
        )
        with pytest.raises(ActivityUnavailableError) as e503:
            client.ingest(sample)
        assert (e503.value.code, e503.value.retryable) == ("activity_http_error", True)
        with pytest.raises(ActivityUnavailableError) as e422:
            client.ingest(sample)
        assert (e422.value.code, e422.value.retryable) == (
            "activity_http_error",
            False,
        )
        with pytest.raises(ActivityUnavailableError) as ebad:
            client.ingest(sample)
        assert ebad.value.code == "activity_invalid_response"
        with pytest.raises(ActivityUnavailableError) as ezid:
            client.ingest(sample)
        assert ezid.value.code == "activity_invalid_response"
        with pytest.raises(ActivityUnavailableError) as ebig:
            client.ingest(sample)
        assert ebig.value.code == "activity_response_too_large"
        assert received_paths == ["/activity/api/events"] * 7
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

    # Missing activity manifest and closed port fail cleanly without leaks.
    unconfigured = LoopbackActivityClient(manifest_loader=lambda: None)
    with pytest.raises(ActivityUnavailableError) as enone:
        unconfigured.ingest(sample)
    assert enone.value.code == "activity_not_configured"

    closed_manifest = Manifest(
        name="activity",
        route="/activity",
        port=port,
        public=False,
        directory=tmp_path,
    )
    with pytest.raises(ActivityUnavailableError) as econn:
        LoopbackActivityClient(manifest=closed_manifest, timeout_seconds=1.0).ingest(
            sample
        )
    assert econn.value.code == "activity_unreachable"
    assert econn.value.__cause__ is None


# ---------------------------------------------------------------------------
# 6. Safe external IDs, scalar extras, canary privacy & end-to-end watcher flow
# ---------------------------------------------------------------------------


def test_all_event_kinds_reasons_and_categories_pass_real_activity_ingest():
    activity_store.initialize()
    doc_id = "doc_" + "a" * 32
    at = "2027-01-10T14:00:00.000000Z"

    events: list[dict[str, Any]] = []
    for i, reason in enumerate(sorted(PROCESSING_ERROR_CODES), start=1):
        events.append(
            build_document_failed_event(
                document_id=doc_id,
                document_version=i,
                reason=reason,
                occurred_at=at,
            )
        )
    for cat, specs in EXPIRY_POLICY_BY_CATEGORY.items():
        for j, spec in enumerate(specs, start=100):
            events.append(
                build_expiry_due_event(
                    document_id=doc_id,
                    document_version=j
                    + sorted(EXPIRY_POLICY_BY_CATEGORY).index(cat) * 10,
                    category=cat,
                    expiry_date="2027-01-20",
                    threshold=spec.name,
                    occurred_at=at,
                )
            )
    tax_event = build_tax_packet_due_event(
        tax_year=2026,
        included_count=12,
        needs_review_count=2,
        unassigned_count=1,
        occurred_at=at,
    )
    assert tax_event["kind"] == EVENT_KIND_TAX_PACKET_DUE
    events.append(tax_event)

    with closing(TestClient(activity_app)) as client:
        for ev in events:
            assert ev["source"] == ACTIVITY_SOURCE
            assert ev["title"] in {
                TITLE_EXPIRY_DUE,
                TITLE_DOCUMENT_FAILED,
                TITLE_TAX_PACKET_DUE,
            }
            assert set(ev) == {
                "source",
                "kind",
                "title",
                "occurred_at",
                "external_id",
                "extra",
            }
            for k, v in ev["extra"].items():
                assert isinstance(k, str)
                assert isinstance(v, (str, int, float, bool)) or v is None
            serialized = json.dumps(ev, separators=(",", ":"))
            assert redact_secrets(serialized) == serialized
            resp = client.post("/activity/api/events", json=ev)
            assert resp.status_code == 200, (ev, resp.text)
            assert resp.json()["created"] is True


def test_canary_privacy_end_to_end_across_documents_activity_watcher_and_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.DEBUG)
    store, _, docs_db = _make_ready_store(tmp_path, seed=CANARY_KEY_SEED)
    activity_store.initialize()
    watchers.initialize()
    automations.initialize()
    automations.install_builtins()

    expiring_doc = _seed_document(
        store,
        category="passport",
        expiry_date="2027-01-20",
        display_name=CANARY_TITLE,
        original_filename=CANARY_FILENAME,
        tags=[CANARY_TAG],
        text=CANARY_OCR,
        source_ref=CANARY_SOURCE_REF,
    )
    failed_doc = _seed_document(
        store,
        state="failed",
        review_state="pending",
        category=None,
        expiry_date=None,
        category_confirmed=False,
        expiry_confirmed=False,
        last_error_code="password_protected_pdf",
        display_name=CANARY_TITLE,
        original_filename=CANARY_FILENAME,
        tags=[CANARY_TAG],
        text=None,
        source_ref=CANARY_SOURCE_REF + "-failed",
    )

    # Check repr privacy on ReminderCandidate before running scan.
    candidates = store.list_reminder_candidates()
    cand_repr = " ".join(repr(c) for c in candidates)
    for canary in (*ALL_CANARIES, "2027-01-20"):
        assert canary not in cand_repr

    with closing(TestClient(activity_app)) as act_client:
        asgi_client = ASGIActivityClient(act_client)
        result = scan_reminders(store, activity_client=asgi_client, now=BASE_NOW)
        assert result.emitted_expiry == 1
        assert result.emitted_failed == 1

        # Feed real activity stream events into real watch_runner + MainThreadService.
        stream_events = act_client.get(
            "/activity/api/events", params={"after": 0}
        ).json()["events"]
        assert len(stream_events) == 2

    class StaticActivity:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self._rows = rows

        async def newest(self) -> int:
            return 0

        async def after(self, cursor: int, limit: int) -> list[dict[str, Any]]:
            return [r for r in self._rows if r["id"] > cursor][:limit]

    async def forbid_judge(*_args: Any):
        raise AssertionError("documents-reminders must never call judge")

    async def deliver_to_main() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        thread = await MainThread.open()
        service = await MainThreadService.open(
            thread, tmp_path / "unused.sock", revision="test"
        )
        runner = watch_runner.Runner(
            StaticActivity(stream_events),  # type: ignore[arg-type]
            watch_runner.host_events(service.enqueue_host_event),
            forbid_judge,  # type: ignore[arg-type]
        )
        await runner.poll()  # initialize cursor to 0
        assert await runner.poll() == 2
        with closing(nm_connect("agent")) as agent_db:
            host_events = [
                dict(row)
                for row in agent_db.execute(
                    "SELECT * FROM main_thread_events"
                ).fetchall()
            ]
            sent_texts = agent_db.execute(
                "SELECT * FROM main_thread_messages"
            ).fetchall()
        assert sent_texts == [], "watcher delivery must never directly text"
        return watchers.hits(), host_events

    hits, host_events = asyncio.run(deliver_to_main())
    assert len(hits) == 2
    assert all(h["outcome"] == "delivered" for h in hits)
    assert len(host_events) == 2

    # Inspect every persisted/logged surface for synthetic privacy canaries.
    receipts_blob = json.dumps(
        [
            (
                r.document_id,
                r.document_version,
                r.threshold,
                r.status,
                r.event_external_id,
                r.emitted_at,
            )
            for doc in (expiring_doc, failed_doc)
            for r in store.list_reminder_receipts(doc.id)
        ]
    )
    events_blob = json.dumps(stream_events)
    hits_blob = json.dumps(hits)
    host_blob = json.dumps(host_events)
    logs_blob = "\n".join(rec.getMessage() for rec in caplog.records)
    docs_db_bytes = docs_db.read_bytes()

    for canary in ALL_CANARIES:
        assert canary not in receipts_blob
        assert canary not in events_blob
        assert canary not in hits_blob
        assert canary not in host_blob
        assert canary not in logs_blob
        assert canary.encode("utf-8") not in docs_db_bytes


def _imported_module_names(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
    return names


def test_documents_and_activity_have_no_direct_text_or_agent_imports():
    repo_root = Path(__file__).resolve().parents[3]
    forbidden_modules = {
        "nm_svc_agent",
        "imessage",
        "linq",
        "message_tool",
        "main_thread",
        "watchers",
    }
    for service_dir in ("services/documents/src", "services/activity/src"):
        for path in (repo_root / service_dir).rglob("*.py"):
            for module_name in _imported_module_names(path):
                parts = set(module_name.split("."))
                assert not (parts & forbidden_modules), (path, module_name)


# ---------------------------------------------------------------------------
# 7. Schedule manifest + scheduled target isolation tests
# ---------------------------------------------------------------------------


def test_documents_manifest_schedules_resolve_and_unready_vault_skips_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    manifest_path = Path(__file__).resolve().parents[1] / "service.toml"
    manifest = load_manifest(manifest_path)
    schedules = {job.name: job for job in manifest.schedule}
    assert set(schedules) == {"reminders-scan", "trash-purge"}
    assert schedules["reminders-scan"].cron == "0 * * * *"
    assert (
        schedules["reminders-scan"].target
        == "nm_svc_documents.reminders:run_scheduled_scan"
    )
    assert schedules["trash-purge"].cron == "15 4 * * *"
    assert (
        schedules["trash-purge"].target
        == "nm_svc_documents.reminders:run_scheduled_trash_purge"
    )
    for job in manifest.schedule:
        fn = resolve_schedule_target(job.target)
        assert callable(fn)

    # Empty isolated NM_DATA_DIR -> scheduled jobs skip cleanly without creating DB or raising.
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path / "empty-data"))
    assert run_scheduled_scan() is None
    assert run_scheduled_trash_purge() is None
    assert not (tmp_path / "empty-data" / "documents" / "documents.db").exists()

    # Unacknowledged store -> skips cleanly without calling activity.
    unready = DocumentStore(
        key_adapter=InMemoryKeyAdapter.from_seed(b"unready-sched"),
        db_path=tmp_path / "unready.db",
    )
    unready.initialize()
    activity = FakeActivityClient()
    assert run_scheduled_scan(store=unready, activity_client=activity) is None
    assert run_scheduled_trash_purge(store=unready) is None
    assert activity.calls == []

    # Ready store: scheduled scan emits and scheduled trash purge deletes expired trash.
    store, _, db_path = _make_ready_store(tmp_path, name="ready-sched.db")
    _seed_document(store, category="warranty", expiry_date="2027-01-20")
    old_doc = _seed_document(store, category="other", expiry_date=None)
    trashed = store.trash_document(old_doc.id, expected_version=old_doc.version)
    cutoff_past = (BASE_NOW - timedelta(days=TRASH_RETENTION_DAYS, seconds=5)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "UPDATE documents SET deleted_at = ? WHERE id = ?",
            (cutoff_past, trashed.id),
        )
        conn.commit()

    scan_res = run_scheduled_scan(store=store, activity_client=activity, now=BASE_NOW)
    assert scan_res is not None and scan_res.emitted_expiry == 1
    purge_res = run_scheduled_trash_purge(store=store, now=BASE_NOW)
    assert purge_res is not None and purge_res.purged_ids == (old_doc.id,)


def _run_manifest_schedules_in_window(
    manifest: Manifest,
    *,
    start: datetime,
    end: datetime,
    monkeypatch: pytest.MonkeyPatch,
) -> list[Any]:
    """Drive `nm_core.scheduler.run_scheduler` deterministically over `[start, end]`."""
    stop = threading.Event()
    now = start

    def advance(seconds: float) -> bool:
        nonlocal now
        now += timedelta(seconds=seconds)
        if now > end:
            stop.set()
            return True
        return False

    monkeypatch.setenv("NM_TZ", "UTC")
    monkeypatch.setattr(stop, "wait", advance)
    run_scheduler(manifest, stop, clock=lambda: now)
    return Runs(manifest).recent()


def test_scheduled_targets_propagate_unexpected_vault_db_and_programming_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(logging.DEBUG)
    # 1. Tampered ciphertext raises VaultCorruptionError from run_scheduled_scan
    #    and releases the scheduled lock so subsequent scans still run.
    store, _, db_path = _make_ready_store(tmp_path, name="tampered.db")
    doc = _seed_document(store, category="warranty", expiry_date="2027-01-20")
    with closing(sqlite3.connect(db_path)) as conn:
        raw = conn.execute(
            "SELECT metadata_ciphertext FROM documents WHERE id = ?", (doc.id,)
        ).fetchone()[0]
        flipped = bytes([raw[0] ^ 0xFF]) + raw[1:]
        conn.execute(
            "UPDATE documents SET metadata_ciphertext = ? WHERE id = ?",
            (flipped, doc.id),
        )
        conn.commit()
    with pytest.raises(VaultCorruptionError):
        run_scheduled_scan(
            store=store, activity_client=FakeActivityClient(), now=BASE_NOW
        )

    healthy_store, _, _ = _make_ready_store(tmp_path, name="healthy-after-err.db")
    _seed_document(healthy_store, category="warranty", expiry_date="2027-01-20")
    healthy_activity = FakeActivityClient()
    res_after = run_scheduled_scan(
        store=healthy_store, activity_client=healthy_activity, now=BASE_NOW
    )
    assert res_after is not None and res_after.emitted_expiry == 1

    # 2. Corrupted vault_state raises VaultCorruptionError from run_scheduled_trash_purge
    #    (not silently mapped to key_unavailable via readiness()).
    corrupt_state_store, _, corrupt_state_db = _make_ready_store(
        tmp_path, name="corrupt-state.db"
    )
    with closing(sqlite3.connect(corrupt_state_db)) as conn:
        conn.execute("UPDATE vault_state SET schema_version = 999 WHERE singleton = 1")
        conn.commit()
    with pytest.raises(VaultCorruptionError):
        run_scheduled_trash_purge(store=corrupt_state_store, now=BASE_NOW)

    # 3. Corrupted default documents.db fails closed with VaultCorruptionError for both targets.
    corrupt_data_dir = tmp_path / "corrupt-default-data"
    corrupt_default_db = corrupt_data_dir / "documents" / "documents.db"
    corrupt_default_db.parent.mkdir(parents=True, exist_ok=True)
    corrupt_default_db.write_bytes(b"not-a-valid-sqlite-database")
    monkeypatch.setenv("NM_DATA_DIR", str(corrupt_data_dir))
    with pytest.raises(VaultCorruptionError):
        run_scheduled_scan(activity_client=FakeActivityClient(), now=BASE_NOW)
    with pytest.raises(VaultCorruptionError):
        run_scheduled_trash_purge(now=BASE_NOW)

    # 4. Unexpected DB errors and programming errors propagate cleanly without leaking text.
    class FailingStore:
        def __init__(self, err: Exception) -> None:
            self._err = err

        def list_reminder_candidates(self, **_kwargs: Any) -> tuple[Any, ...]:
            raise self._err

        def purge_expired_trash(self, **_kwargs: Any) -> Any:
            raise self._err

    for exc in (
        sqlite3.OperationalError(f"db locked {CANARY_TITLE}"),
        DatabaseBusy(f"busy {CANARY_FILENAME}"),
        RuntimeError(f"programming bug {CANARY_OCR}"),
    ):
        failing_store = FailingStore(exc)
        with pytest.raises(type(exc)):
            run_scheduled_scan(
                store=failing_store,  # type: ignore[arg-type]
                activity_client=FakeActivityClient(),
                now=BASE_NOW,
            )
        with pytest.raises(type(exc)):
            run_scheduled_trash_purge(
                store=failing_store,  # type: ignore[arg-type]
                now=BASE_NOW,
            )

    # Unexpected programming error inside activity_client also propagates from run_scheduled_scan.
    prog_store, _, _ = _make_ready_store(tmp_path, name="prog-err.db")
    _seed_document(prog_store, category="warranty", expiry_date="2027-01-20")
    buggy_activity = FakeActivityClient()
    buggy_activity.fail_next.append(RuntimeError(f"client bug {CANARY_OCR}"))
    with pytest.raises(RuntimeError):
        run_scheduled_scan(
            store=prog_store, activity_client=buggy_activity, now=BASE_NOW
        )

    logs_blob = "\n".join(rec.getMessage() for rec in caplog.records)
    for canary in (CANARY_TITLE, CANARY_FILENAME, CANARY_OCR):
        assert canary not in logs_blob


def test_scheduled_targets_keep_expected_key_unavailable_and_activity_outage_clean(
    tmp_path: Path,
):
    store, _, db_path = _make_ready_store(tmp_path, name="locked-sched.db")
    _seed_document(store, category="warranty", expiry_date="2027-01-20")

    locked_store = DocumentStore(
        key_adapter=InMemoryKeyAdapter.unavailable("keychain_locked"),
        db_path=db_path,
    )
    locked_store.initialize()
    activity = FakeActivityClient()
    assert (
        run_scheduled_scan(store=locked_store, activity_client=activity, now=BASE_NOW)
        is None
    )
    assert run_scheduled_trash_purge(store=locked_store, now=BASE_NOW) is None
    assert activity.calls == []

    # Represented activity outage returns ReminderScanResult cleanly without raising
    # and commits no receipt so the next scan retries.
    outage_activity = FakeActivityClient()
    outage_activity.fail_next.append(ActivityUnavailableError("activity_unreachable"))
    outage_res = run_scheduled_scan(
        store=store, activity_client=outage_activity, now=BASE_NOW
    )
    assert outage_res is not None
    assert outage_res.activity_errors == 1
    assert outage_res.emitted_total == 0

    retry_res = run_scheduled_scan(
        store=store, activity_client=outage_activity, now=BASE_NOW
    )
    assert retry_res is not None
    assert retry_res.activity_errors == 0
    assert retry_res.emitted_expiry == 1


def test_real_scheduler_records_failed_runs_for_unexpected_errors_and_succeeds_when_expected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(logging.DEBUG)
    manifest = load_manifest(Path(__file__).resolve().parents[1] / "service.toml")
    # 03:59 -> 04:20 UTC hits reminders-scan (04:00) and trash-purge (04:15) once each.
    start = datetime(2027, 1, 10, 3, 59, 0, tzinfo=UTC)
    end = datetime(2027, 1, 10, 4, 20, 0, tzinfo=UTC)

    # A. Expected setup_required on fresh NM_DATA_DIR -> both manifest targets succeed cleanly.
    setup_data = tmp_path / "sched-setup"
    monkeypatch.setenv("NM_DATA_DIR", str(setup_data))
    setup_receipts = _run_manifest_schedules_in_window(
        manifest, start=start, end=end, monkeypatch=monkeypatch
    )
    by_sched = {r.schedule: r for r in setup_receipts}
    assert set(by_sched) == {"reminders-scan", "trash-purge"}
    assert by_sched["reminders-scan"].status == "succeeded"
    assert by_sched["trash-purge"].status == "succeeded"

    # B. Expected key_unavailable on acknowledged DB -> both manifest targets succeed cleanly.
    locked_data = tmp_path / "sched-locked"
    monkeypatch.setenv("NM_DATA_DIR", str(locked_data))
    default_db = locked_data / "documents" / "documents.db"
    ready_adapter = InMemoryKeyAdapter.from_seed(b"sched-locked-seed")
    seeded = DocumentStore(key_adapter=ready_adapter, db_path=default_db)
    seeded.initialize()
    seeded.acknowledge_recovery()
    monkeypatch.setattr(
        documents_store_module,
        "default_key_adapter",
        lambda: InMemoryKeyAdapter.unavailable("keychain_locked"),
    )
    locked_receipts = _run_manifest_schedules_in_window(
        manifest, start=start, end=end, monkeypatch=monkeypatch
    )
    locked_by_sched = {r.schedule: r for r in locked_receipts}
    assert locked_by_sched["reminders-scan"].status == "succeeded"
    assert locked_by_sched["trash-purge"].status == "succeeded"

    # C. Expected activity outage on ready DB -> reminders-scan succeeds with represented error.
    outage_data = tmp_path / "sched-outage"
    monkeypatch.setenv("NM_DATA_DIR", str(outage_data))
    outage_db = outage_data / "documents" / "documents.db"
    outage_adapter = InMemoryKeyAdapter.from_seed(b"sched-outage-seed")
    outage_store = DocumentStore(key_adapter=outage_adapter, db_path=outage_db)
    outage_store.initialize()
    outage_store.acknowledge_recovery()
    outage_expiry = (datetime.now(UTC).date() + timedelta(days=5)).isoformat()
    outage_doc = _seed_document(
        outage_store, category="warranty", expiry_date=outage_expiry
    )
    outage_activity = FakeActivityClient()
    outage_activity.fail_next.append(ActivityUnavailableError("activity_unreachable"))
    monkeypatch.setattr(
        documents_store_module, "default_key_adapter", lambda: outage_adapter
    )
    monkeypatch.setattr(
        documents_reminders, "default_activity_client", lambda: outage_activity
    )
    outage_receipts = _run_manifest_schedules_in_window(
        manifest, start=start, end=end, monkeypatch=monkeypatch
    )
    outage_by_sched = {r.schedule: r for r in outage_receipts}
    assert outage_by_sched["reminders-scan"].status == "succeeded"
    assert outage_by_sched["trash-purge"].status == "succeeded"
    assert len(outage_activity.calls) == 1
    assert outage_store.list_reminder_receipts(outage_doc.id) == ()

    # D. Unexpected VaultCorruptionError (tampered doc ciphertext) and unexpected
    #    programming/DB error in trash-purge -> scheduler records BOTH as failed
    #    with content-free reasons.
    fail_data = tmp_path / "sched-fail"
    monkeypatch.setenv("NM_DATA_DIR", str(fail_data))
    fail_db = fail_data / "documents" / "documents.db"
    fail_adapter = InMemoryKeyAdapter.from_seed(b"sched-fail-seed")
    fail_store = DocumentStore(key_adapter=fail_adapter, db_path=fail_db)
    fail_store.initialize()
    fail_store.acknowledge_recovery()
    doc = _seed_document(fail_store, category="warranty", expiry_date="2027-01-20")
    with closing(sqlite3.connect(fail_db)) as conn:
        raw = conn.execute(
            "SELECT metadata_ciphertext FROM documents WHERE id = ?", (doc.id,)
        ).fetchone()[0]
        conn.execute(
            "UPDATE documents SET metadata_ciphertext = ? WHERE id = ?",
            (bytes([raw[0] ^ 0xFF]) + raw[1:], doc.id),
        )
        conn.commit()
    monkeypatch.setattr(
        documents_store_module, "default_key_adapter", lambda: fail_adapter
    )
    monkeypatch.setattr(
        DocumentStore,
        "purge_expired_trash",
        lambda _self, **_kwargs: (_ for _ in ()).throw(
            RuntimeError(f"purge failure {CANARY_OCR}")
        ),
    )

    fail_receipts = _run_manifest_schedules_in_window(
        manifest, start=start, end=end, monkeypatch=monkeypatch
    )
    fail_by_sched = {r.schedule: r for r in fail_receipts}
    assert fail_by_sched["reminders-scan"].status == "failed"
    assert fail_by_sched["reminders-scan"].summary == (
        "scheduled job failed: vault_corrupted"
    )
    assert fail_by_sched["trash-purge"].status == "failed"
    assert fail_by_sched["trash-purge"].summary == (
        "scheduled job failed: RuntimeError"
    )
    with closing(nm_connect("documents")) as conn:
        sched_rows = dict(
            conn.execute("SELECT name, status FROM schedule_runs").fetchall()
        )
    assert sched_rows == {"reminders-scan": "error", "trash-purge": "error"}
    logs_blob = "\n".join(rec.getMessage() for rec in caplog.records)
    assert CANARY_OCR not in logs_blob
    assert CANARY_OCR not in fail_by_sched["trash-purge"].summary


@pytest.mark.parametrize(
    "kwargs",
    [
        {
            "doc_id": "bad-id",
            "document_version": 1,
            "emitted_threshold": "30d",
            "event_external_id": "expiry:bad-id:1:30d",
            "emitted_at": "2027-01-10T14:00:00.000000Z",
        },
        {
            "document_version": 0,
            "emitted_threshold": "30d",
            "event_external_id": "expiry:{id}:0:30d",
            "emitted_at": "2027-01-10T14:00:00.000000Z",
        },
        {
            "document_version": 1,
            "emitted_threshold": "15d",
            "event_external_id": "expiry:{id}:1:15d",
            "emitted_at": "2027-01-10T14:00:00.000000Z",
        },
        {
            "document_version": 1,
            "emitted_threshold": "30d",
            "event_external_id": "expiry:{id}:1:7d",
            "emitted_at": "2027-01-10T14:00:00.000000Z",
        },
        {
            "document_version": 1,
            "emitted_threshold": "failed",
            "event_external_id": "failed:{id}:1",
            "emitted_at": "2027-01-10T14:00:00.000000Z",
            "skipped_thresholds": ("30d",),
        },
        {
            "document_version": 1,
            "emitted_threshold": "30d",
            "event_external_id": "expiry:{id}:1:30d",
            "emitted_at": "2027-01-10T14:00:00.000000Z",
            "skipped_thresholds": ("30d",),
        },
    ],
)
def test_record_reminder_receipts_rejects_invalid_inputs(
    tmp_path: Path, kwargs: dict[str, Any]
):
    store, _, _ = _make_ready_store(tmp_path)
    doc = _seed_document(store, category="passport", expiry_date="2027-01-25")
    params = dict(kwargs)
    doc_id = params.pop("doc_id", doc.id)
    params["event_external_id"] = params["event_external_id"].format(id=doc_id)
    with pytest.raises(ValueError):
        store.record_reminder_receipts(doc_id, **params)
    assert store.list_reminder_receipts(doc.id) == ()


def test_direct_scan_fails_closed_when_vault_is_not_ready(tmp_path: Path):
    unready = DocumentStore(
        key_adapter=InMemoryKeyAdapter.from_seed(b"not-ready-direct"),
        db_path=tmp_path / "not-ready.db",
    )
    unready.initialize()
    with pytest.raises(VaultNotReadyError) as err:
        scan_reminders(unready, activity_client=FakeActivityClient(), now=BASE_NOW)
    assert err.value.code == "setup_required"


# ---------------------------------------------------------------------------
# 8. Schema upgrade from pre-R5 reminder_receipts and rollback compatibility
# ---------------------------------------------------------------------------


def test_pre_r5_reminder_receipts_schema_upgrade_constraints_and_rollback_safety(
    tmp_path: Path,
):
    store, adapter, db_path = _make_ready_store(tmp_path, name="upgrade.db")
    doc = _seed_document(store, category="passport", expiry_date="2027-01-20")

    # Replace `reminder_receipts` with the exact pre-R5 table and seed one legacy row.
    legacy_ext = f"expiry:{doc.id}:{doc.version}:180d"
    legacy_ts = "2026-08-01T10:00:00.000000Z"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("DROP TABLE reminder_receipts")
        conn.execute(PRE_R5_REMINDER_RECEIPTS_DDL)
        conn.execute(
            "INSERT INTO reminder_receipts "
            "(document_id, document_version, threshold, event_external_id, emitted_at) "
            "VALUES (?, ?, '180d', ?, ?)",
            (doc.id, doc.version, legacy_ext, legacy_ts),
        )
        conn.commit()

    # Re-initialize upgrades in place, preserves legacy row as status='emitted', and is idempotent.
    upgraded_store = DocumentStore(key_adapter=adapter, db_path=db_path)
    upgraded_store.initialize()
    upgraded_store.initialize()

    receipts = upgraded_store.list_reminder_receipts(doc.id)
    assert len(receipts) == 1
    assert receipts[0].threshold == "180d"
    assert receipts[0].status == "emitted"
    assert receipts[0].event_external_id == legacy_ext
    assert receipts[0].emitted_at == legacy_ts

    # Upgraded table accepts skipped rows with NULL activity fields (multiple NULLs allowed),
    # defaults legacy 5-column INSERTs to 'emitted', and enforces strict CHECK invariants.
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        # Legacy 5-column insert works with DEFAULT 'emitted'.
        conn.execute(
            "INSERT INTO reminder_receipts "
            "(document_id, document_version, threshold, event_external_id, emitted_at) "
            "VALUES (?, ?, '90d', ?, ?)",
            (doc.id, doc.version, f"expiry:{doc.id}:{doc.version}:90d", legacy_ts),
        )
        # Multiple skipped rows with NULL event_external_id / emitted_at succeed.
        conn.execute(
            "INSERT INTO reminder_receipts "
            "(document_id, document_version, threshold, status, event_external_id, emitted_at) "
            "VALUES (?, ?, '30d', 'skipped', NULL, NULL)",
            (doc.id, doc.version),
        )
        conn.execute(
            "INSERT INTO reminder_receipts "
            "(document_id, document_version, threshold, status, event_external_id, emitted_at) "
            "VALUES (?, ?, '7d', 'skipped', NULL, NULL)",
            (doc.id, doc.version),
        )
        conn.commit()

        # Invalid status or mismatched nullability rejected by SQLite CHECK.
        bad_rows = [
            ("expired", "pending", None, None),
            ("expired", "emitted", None, legacy_ts),
            ("expired", "emitted", "", legacy_ts),
            ("expired", "emitted", f"expiry:{doc.id}:{doc.version}:expired", None),
            ("expired", "emitted", f"expiry:{doc.id}:{doc.version}:expired", ""),
            (
                "expired",
                "skipped",
                f"expiry:{doc.id}:{doc.version}:expired",
                None,
            ),
            ("expired", "skipped", None, legacy_ts),
            # Duplicate non-NULL event_external_id rejected by UNIQUE.
            ("expired", "emitted", legacy_ext, legacy_ts),
        ]
        for threshold, status, ext_id, emitted_at in bad_rows:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO reminder_receipts "
                    "(document_id, document_version, threshold, status, event_external_id, emitted_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (doc.id, doc.version, threshold, status, ext_id, emitted_at),
                )

    # Rollback safety: pre-R5 CREATE TABLE IF NOT EXISTS is a no-op, inspect_db_state
    # remains valid, and ON DELETE CASCADE still removes both emitted and skipped rows.
    assert inspect_db_state(db_path).corrupted is False
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            PRE_R5_REMINDER_RECEIPTS_DDL.replace(
                "CREATE TABLE ", "CREATE TABLE IF NOT EXISTS "
            )
        )
        conn.commit()

    trashed = upgraded_store.trash_document(doc.id, expected_version=doc.version)
    upgraded_store.purge_document(
        doc.id,
        expected_version=trashed.version,
        confirmation=purge_confirmation_token(doc.id),
    )
    with closing(sqlite3.connect(db_path)) as conn:
        remaining = conn.execute(
            "SELECT COUNT(*) FROM reminder_receipts WHERE document_id = ?",
            (doc.id,),
        ).fetchone()[0]
    assert remaining == 0
