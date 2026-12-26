"""Exhaustive offline security, streaming ZIP, and event tests for NM-268 R6 tax."""

from __future__ import annotations

import ast
import asyncio
import csv
import gc
import io
import json
import logging
import shutil
import sqlite3
import struct
import subprocess
import threading
import tracemalloc
import weakref
import zipfile
from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from nm_core.config import log_dir
from nm_core.db import connect as nm_connect
from nm_core.manifest import load_manifest
from nm_core.redaction import redact_secrets
from nm_core.runs import Runs
from nm_core.scheduler import run_scheduler
from nm_svc_activity import store as activity_store
from nm_svc_activity.app import app as activity_app
from nm_svc_agent import automations, watch_runner, watchers
from nm_svc_agent.main_service import MainThreadService
from nm_svc_agent.main_thread import MainThread
from nm_svc_documents import api as documents_api
from nm_svc_documents import reminders as documents_reminders
from nm_svc_documents import store as documents_store_module
from nm_svc_documents import tax as documents_tax
from nm_svc_documents.app import create_app
from nm_svc_documents.errors import (
    DocumentNotFoundError,
    DocumentStateError,
    DomainValidationError,
    VaultCorruptionError,
    VaultNotReadyError,
    VersionConflictError,
)
from nm_svc_documents.keys import InMemoryKeyAdapter
from nm_svc_documents.reminders import (
    EVENT_KIND_TAX_PACKET_DUE,
    TITLE_TAX_PACKET_DUE,
    ActivityIngestReceipt,
    ActivityUnavailableError,
    run_scheduled_scan,
    scan_reminders,
    scan_tax_packet_due,
    startup_catch_up,
)
from nm_svc_documents.store import MAX_DOCUMENT_BYTES, DocumentStore, inspect_db_state
from nm_svc_documents.tax import (
    MAX_TAX_EXPORT_BYTES,
    MAX_TAX_SCAN_ROWS,
    TAX_INDEX_CSV_COLUMNS,
    TAX_INDEX_ENTRY_NAME,
    StreamingZipWriter,
    TaxExportBlockedError,
    TaxExportEntry,
    build_tax_year_summary,
    calculate_tax_index_csv_bytes,
    calculate_tax_zip_size,
    iter_tax_index_csv_chunks,
    iter_tax_zip_bytes,
    plan_tax_export,
    safe_tax_download_filename,
    safe_tax_entry_name,
    sanitize_csv_cell,
    target_prior_tax_year,
    validate_tax_year,
    validate_zip_entry_name,
)
from starlette.datastructures import Headers

TAX_URL = "/documents/api/tax"
KEY_SEED = b"SYNTHETIC-R6-TAX-KEY-SEED-CANARY-9012"
CANARY_FILENAME = "../../SYNTHETIC-FILENAME-CANARY-4412.pdf"
CANARY_DISPLAY = "CANARY-DISPLAY-NAME-7731"
CANARY_OCR = "CANARY-OCR-TEXT-8819 SIN 999-888-777"
CANARY_SOURCE_REF = "imsg-canary-source-6642"
CANARY_INVALID = "SYNTHETIC-INVALID-CANARY-5501"

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"P" * 128
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"J" * 128
WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"W" * 128
HEIC_BYTES = b"\x00\x00\x00\x18ftypheic" + b"H" * 128
HEIF_BYTES = b"\x00\x00\x00\x18ftypmif1" + b"F" * 128
PDF_BYTES = b"%PDF-1.7\n% SYNTHETIC-R6-TAX-PDF\n%%EOF\n"

UNZIP_BIN = shutil.which("unzip")
DITTO_BIN = shutil.which("ditto")


def _make_ready_store(
    tmp_path: Path,
    *,
    name: str = "tax.db",
    seed: bytes = KEY_SEED,
) -> tuple[DocumentStore, InMemoryKeyAdapter, Path]:
    db_path = tmp_path / name
    adapter = InMemoryKeyAdapter.from_seed(seed)
    store = DocumentStore(key_adapter=adapter, db_path=db_path)
    store.initialize()
    store.acknowledge_recovery()
    return store, adapter, db_path


def _seed_doc(
    store: DocumentStore,
    *,
    body: bytes = PDF_BYTES,
    mime: str = "application/pdf",
    source_kind: str = "web",
    source_ref: str | None = None,
    state: str = "ready",
    review_state: str = "none",
    category: str | None = "tax_receipt",
    tax_year: int | None = 2025,
    issue_date: str | None = "2026-02-10",
    expiry_date: str | None = None,
    display_name: str | None = "2025 Synthetic Tax Slip",
    original_filename: str = CANARY_FILENAME,
    category_confirmed: bool = True,
    tax_year_confirmed: bool = True,
    issue_confirmed: bool = True,
    expiry_confirmed: bool = False,
    needs_review: bool | None = None,
    reasons: list[str] | None = None,
    candidates: list[dict[str, Any]] | None = None,
    text: str | None = CANARY_OCR,
    last_error_code: str | None = None,
    created_at: str | None = None,
    trash: bool = False,
):
    effective_needs_review = (
        review_state == "pending" if needs_review is None else needs_review
    )
    metadata: dict[str, Any] = {
        "display_name": display_name,
        "original_filename": original_filename,
        "category": category,
        "issue_date": issue_date,
        "expiry_date": expiry_date,
        "tax_year": tax_year,
        "tags": ["synthetic-tax"],
        "reminders_enabled": True,
        "needs_review": effective_needs_review,
        "reasons": reasons if reasons is not None else [],
        "candidates": candidates if candidates is not None else [],
        "confirmations": {
            "category": category_confirmed,
            "issue_date": issue_confirmed,
            "expiry_date": expiry_confirmed,
            "tax_year": tax_year_confirmed,
        },
    }
    ingested = store.ingest(
        body,
        mime=mime,
        source_kind=source_kind,  # type: ignore[arg-type]
        source_ref=source_ref,
        metadata=metadata,
    )
    if state == "processing":
        summary = store.get_summary(ingested.id)
        assert summary is not None
    elif state == "failed":
        summary = store.update_content(
            ingested.id,
            expected_version=ingested.version,
            metadata=metadata,
            text=None,
            state="failed",
            review_state=review_state,  # type: ignore[arg-type]
            last_error_code=last_error_code or "corrupt_pdf",
        )
        with closing(sqlite3.connect(store._resolved_db_path())) as conn, conn:
            conn.execute(
                "UPDATE document_jobs SET state = 'failed', attempts = 1 WHERE document_id = ?",
                (ingested.id,),
            )
    else:
        summary = store.update_content(
            ingested.id,
            expected_version=ingested.version,
            metadata=metadata,
            text=text or "",
            state=state,  # type: ignore[arg-type]
            review_state=review_state,  # type: ignore[arg-type]
        )
        with closing(sqlite3.connect(store._resolved_db_path())) as conn, conn:
            conn.execute(
                "UPDATE document_jobs SET state = 'done', attempts = 1 WHERE document_id = ?",
                (ingested.id,),
            )

    if created_at is not None:
        with closing(sqlite3.connect(store._resolved_db_path())) as conn, conn:
            conn.execute(
                "UPDATE documents SET created_at = ? WHERE id = ?",
                (created_at, summary.id),
            )
        refreshed = store.get_summary(summary.id)
        assert refreshed is not None
        summary = refreshed

    if trash:
        summary = store.trash_document(summary.id, expected_version=summary.version)
    return summary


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
        return ActivityIngestReceipt(
            event_id=int(body["id"]),
            created=bool(body["created"]),
        )


def _assert_error(resp, status: int, code: str) -> None:
    assert resp.status_code == status
    assert resp.headers["cache-control"] == "no-store"
    assert set(resp.json()) == {"code", "detail"}
    assert resp.json()["code"] == code
    assert CANARY_INVALID not in resp.text


def _verify_zip_with_system_tools(
    tmp_path: Path,
    zip_bytes: bytes,
    expected_files: Mapping[str, bytes],
) -> None:
    """Verify archive integrity and exact extracted bytes via Python and system unzip/ditto."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        assert zf.testzip() is None
        infos = zf.infolist()
        assert [info.filename for info in infos] == list(expected_files)
        for info in infos:
            assert info.compress_type == zipfile.ZIP_STORED
            assert info.flag_bits == 0x0808
            assert zf.read(info.filename) == expected_files[info.filename]

    if UNZIP_BIN is not None:
        work = tmp_path / "sys-unzip"
        work.mkdir(exist_ok=True)
        archive = work / "packet.zip"
        archive.write_bytes(zip_bytes)
        try:
            test_res = subprocess.run(
                [UNZIP_BIN, "-t", str(archive)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert test_res.returncode == 0, (test_res.stdout, test_res.stderr)
            extract_dir = work / "extracted"
            if extract_dir.exists():
                shutil.rmtree(extract_dir)
            extract_dir.mkdir()
            ext_res = subprocess.run(
                [UNZIP_BIN, "-q", str(archive), "-d", str(extract_dir)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert ext_res.returncode == 0, (ext_res.stdout, ext_res.stderr)
            extracted_names = sorted(p.name for p in extract_dir.iterdir())
            assert extracted_names == sorted(expected_files)
            for name, raw in expected_files.items():
                assert (extract_dir / name).read_bytes() == raw
        finally:
            shutil.rmtree(work, ignore_errors=True)

    if DITTO_BIN is not None:
        work = tmp_path / "sys-ditto"
        work.mkdir(exist_ok=True)
        archive = work / "packet.zip"
        archive.write_bytes(zip_bytes)
        try:
            extract_dir = work / "extracted"
            extract_dir.mkdir()
            ditto_res = subprocess.run(
                [DITTO_BIN, "-x", "-k", str(archive), str(extract_dir)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert ditto_res.returncode == 0, (ditto_res.stdout, ditto_res.stderr)
            for name, raw in expected_files.items():
                assert (extract_dir / name).read_bytes() == raw
        finally:
            shutil.rmtree(work, ignore_errors=True)


def _assert_zip_rejected_by_tools(tmp_path: Path, partial_bytes: bytes) -> None:
    with (
        pytest.raises(zipfile.BadZipFile),
        zipfile.ZipFile(io.BytesIO(partial_bytes), "r") as zf,
    ):
        zf.testzip()
    if UNZIP_BIN is not None:
        work = tmp_path / "sys-unzip-corrupt"
        work.mkdir(exist_ok=True)
        archive = work / "partial.zip"
        archive.write_bytes(partial_bytes)
        try:
            res = subprocess.run(
                [UNZIP_BIN, "-t", str(archive)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode != 0
        finally:
            shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# 1. Strict year / query / ack validation and bucket accuracy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_year",
    [
        "1969",
        "2101",
        "0000",
        "25",
        "02025",
        "20250",
        "+2025",
        "-2025",
        "abcd",
        "2025.0",
    ],
)
def test_strict_tax_year_rejection(tmp_path: Path, bad_year: str):
    _store, adapter, db_path = _make_ready_store(tmp_path)
    app = create_app(key_adapter=adapter, db_path=db_path)
    with TestClient(app) as client:
        _assert_error(client.get(f"{TAX_URL}/{bad_year}"), 422, "invalid_tax_year")
        _assert_error(
            client.get(f"{TAX_URL}/{bad_year}/export"), 422, "invalid_tax_year"
        )
    for bad_obj in (1969, 2101, True, False, "2025", None, 2025.0):
        with pytest.raises(DomainValidationError) as err:
            validate_tax_year(bad_obj)
        assert err.value.code == "invalid_tax_year"


@pytest.mark.parametrize(
    ("suffix", "query", "code"),
    [
        ("", "limit=0", "invalid_pagination"),
        ("", "limit=501", "invalid_pagination"),
        ("", "limit=-5", "invalid_pagination"),
        ("", "limit=abc", "invalid_pagination"),
        ("", "limit=1&limit=2", "invalid_query"),
        ("", f"unknown={CANARY_INVALID}", "invalid_query"),
        ("/export", "acknowledge_review_gaps=1", "invalid_query"),
        ("/export", "acknowledge_review_gaps=0", "invalid_query"),
        ("/export", "acknowledge_review_gaps=yes", "invalid_query"),
        ("/export", "acknowledge_review_gaps=TRUE", "invalid_query"),
        ("/export", "acknowledge_review_gaps=", "invalid_query"),
        (
            "/export",
            "acknowledge_review_gaps=true&acknowledge_review_gaps=true",
            "invalid_query",
        ),
        ("/export", f"extra={CANARY_INVALID}", "invalid_query"),
    ],
)
def test_strict_tax_query_validation(
    tmp_path: Path, suffix: str, query: str, code: str
):
    _, adapter, db_path = _make_ready_store(tmp_path)
    app = create_app(key_adapter=adapter, db_path=db_path)
    with TestClient(app) as client:
        _assert_error(client.get(f"{TAX_URL}/2025{suffix}?{query}"), 422, code)


def test_exact_bucketing_deterministic_order_and_bounded_rows(tmp_path: Path):
    db_path = tmp_path / "tax.db"
    adapter = InMemoryKeyAdapter.from_seed(KEY_SEED)
    app = create_app(key_adapter=adapter, db_path=db_path)
    with TestClient(app) as client:
        # Acknowledge after startup so the runner does not race the `processing` fixture.
        store = app.state.store
        store.acknowledge_recovery()

        # Included (3): ready/none, ready/reviewed, failed/reviewed (operator-confirmed)
        inc_1 = _seed_doc(
            store,
            display_name="2025 T4 Primary",
            state="ready",
            review_state="none",
            tax_year=2025,
            created_at="2026-02-01T10:00:00.000000Z",
        )
        inc_2 = _seed_doc(
            store,
            display_name="2025 T5 Reviewed",
            state="ready",
            review_state="reviewed",
            tax_year=2025,
            mime="image/png",
            body=PNG_BYTES,
            created_at="2026-02-02T10:00:00.000000Z",
        )
        inc_3 = _seed_doc(
            store,
            display_name="2025 Password-Protected Slip",
            state="failed",
            review_state="reviewed",
            needs_review=False,
            tax_year=2025,
            last_error_code="password_protected_pdf",
            created_at="2026-02-03T10:00:00.000000Z",
        )

        # Needs review (6): pending, unconfirmed tax_year, unconfirmed category,
        # processing with preserved tax_year, unreviewed failed, category mismatch.
        rev_pending = _seed_doc(
            store,
            display_name="2025 Low Conf",
            state="needs_review",
            review_state="pending",
            tax_year=2025,
            tax_year_confirmed=False,
            reasons=["low_ocr_confidence"],
            created_at="2026-02-04T10:00:00.000000Z",
        )
        rev_unconf_year = _seed_doc(
            store,
            display_name="2025 Unconfirmed Year",
            state="ready",
            review_state="none",
            needs_review=False,
            tax_year=2025,
            tax_year_confirmed=False,
            created_at="2026-02-05T10:00:00.000000Z",
        )
        rev_unconf_cat = _seed_doc(
            store,
            display_name="2025 Unconfirmed Category",
            state="ready",
            review_state="none",
            needs_review=False,
            tax_year=2025,
            category_confirmed=False,
            created_at="2026-02-06T10:00:00.000000Z",
        )
        rev_failed = _seed_doc(
            store,
            display_name="2025 Failed Unreviewed",
            state="failed",
            review_state="pending",
            tax_year=2025,
            created_at="2026-02-08T10:00:00.000000Z",
        )
        rev_mismatch = _seed_doc(
            store,
            display_name="2025 Mismatch Category",
            state="needs_review",
            review_state="pending",
            category="insurance",
            tax_year=2025,
            category_confirmed=False,
            tax_year_confirmed=False,
            reasons=["category_tax_year_mismatch"],
            created_at="2026-02-09T10:00:00.000000Z",
        )

        # Unassigned (3): tax_receipt with tax_year=None (ready & needs_review),
        # plus unconfirmed conflicting category with tax_receipt candidate.
        un_1 = _seed_doc(
            store,
            display_name="Charity Receipt No Year",
            state="ready",
            review_state="none",
            category="tax_receipt",
            tax_year=None,
            tax_year_confirmed=False,
            created_at="2026-02-10T10:00:00.000000Z",
        )
        un_2 = _seed_doc(
            store,
            display_name="Tax Receipt Pending",
            state="needs_review",
            review_state="pending",
            category="tax_receipt",
            tax_year=None,
            category_confirmed=False,
            tax_year_confirmed=False,
            created_at="2026-02-11T10:00:00.000000Z",
        )
        un_3 = _seed_doc(
            store,
            display_name="Conflicting Tax Candidate",
            state="needs_review",
            review_state="pending",
            category="insurance",
            tax_year=None,
            category_confirmed=False,
            tax_year_confirmed=False,
            candidates=[
                {"category": "insurance", "score": 5},
                {"category": "tax_receipt", "score": 4},
            ],
            created_at="2026-02-12T10:00:00.000000Z",
        )

        # Excluded (6): other tax year, trashed 2025, trashed unassigned, confirmed passport,
        # confirmed warranty with unconfirmed expiry, uncategorized failed corrupt PDF.
        _seed_doc(store, display_name="2024 T4", tax_year=2024)
        _seed_doc(store, display_name="2025 Trashed", tax_year=2025, trash=True)
        _seed_doc(store, display_name="Unassigned Trashed", tax_year=None, trash=True)
        _seed_doc(
            store,
            display_name="Passport",
            category="passport",
            tax_year=None,
            expiry_date="2030-05-01",
            expiry_confirmed=True,
            tax_year_confirmed=False,
        )
        _seed_doc(
            store,
            display_name="Warranty Unconfirmed Expiry",
            state="needs_review",
            review_state="pending",
            category="warranty",
            tax_year=None,
            expiry_date="2028-01-01",
            category_confirmed=True,
            expiry_confirmed=False,
            tax_year_confirmed=False,
        )
        _seed_doc(
            store,
            display_name="Unrelated Corrupt PDF",
            state="failed",
            review_state="pending",
            category=None,
            tax_year=None,
            category_confirmed=False,
            tax_year_confirmed=False,
        )
        # Seed processing doc last (with earlier created_at) to also verify sort order.
        rev_processing = _seed_doc(
            store,
            display_name="2025 Reprocessing",
            state="processing",
            review_state="none",
            needs_review=False,
            tax_year=2025,
            created_at="2026-02-07T10:00:00.000000Z",
        )

        resp = client.get(f"{TAX_URL}/2025")
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-store"
        body = resp.json()

        assert body["tax_year"] == 2025
        assert "assigned to this year" in body["scope_notice"].lower()
        assert "complete" not in body["scope_notice"].lower()
        assert body["counts"] == {"included": 3, "needs_review": 6, "unassigned": 3}
        assert body["has_review_gaps"] is True
        assert body["export_requires_acknowledgement"] is True
        assert body["truncated"] == {
            "included": False,
            "needs_review": False,
            "unassigned": False,
            "scan": False,
        }
        assert [row["id"] for row in body["included"]] == [inc_1.id, inc_2.id, inc_3.id]
        assert [row["entry_name"] for row in body["included"]] == [
            f"tax_receipt-{inc_1.id}.pdf",
            f"tax_receipt-{inc_2.id}.png",
            f"tax_receipt-{inc_3.id}.pdf",
        ]
        assert [row["id"] for row in body["needs_review"]] == [
            rev_pending.id,
            rev_unconf_year.id,
            rev_unconf_cat.id,
            rev_processing.id,
            rev_failed.id,
            rev_mismatch.id,
        ]
        assert all(row["entry_name"] is None for row in body["needs_review"])
        assert [row["id"] for row in body["unassigned"]] == [un_1.id, un_2.id, un_3.id]
        assert all(row["entry_name"] is None for row in body["unassigned"])

        # Privacy: no original_filename or OCR text leaks into summary JSON.
        assert CANARY_FILENAME not in resp.text
        assert CANARY_OCR not in resp.text

        # Bounded rows (`limit=2`) still report exact full counts and truncation flags.
        bounded = client.get(f"{TAX_URL}/2025?limit=2").json()
        assert bounded["counts"] == {"included": 3, "needs_review": 6, "unassigned": 3}
        assert bounded["limit"] == 2
        assert len(bounded["included"]) == 2
        assert len(bounded["needs_review"]) == 2
        assert len(bounded["unassigned"]) == 2
        assert bounded["truncated"] == {
            "included": True,
            "needs_review": True,
            "unassigned": True,
            "scan": False,
        }

        # Deterministic tie-breaking on identical `created_at` uses `id ASC`.
        same_ts = "2026-03-01T00:00:00.000000Z"
        tie_a = _seed_doc(store, tax_year=2023, created_at=same_ts)
        tie_b = _seed_doc(store, tax_year=2023, created_at=same_ts)
        tie_summary = client.get(f"{TAX_URL}/2023").json()
        assert [row["id"] for row in tie_summary["included"]] == sorted(
            [tie_a.id, tie_b.id]
        )


def test_review_gap_acknowledgement_enforced_for_both_gap_kinds(tmp_path: Path):
    store, adapter, db_path = _make_ready_store(tmp_path)
    app = create_app(key_adapter=adapter, db_path=db_path)

    with TestClient(app) as client:
        # Clean empty year: no ack required (omitted, false, true all succeed).
        for query in (
            "",
            "?acknowledge_review_gaps=false",
            "?acknowledge_review_gaps=true",
        ):
            r = client.get(f"{TAX_URL}/2025/export{query}")
            assert r.status_code == 200
            assert r.headers["cache-control"] == "no-store"
            assert (
                r.headers["content-disposition"]
                == 'attachment; filename="tax-packet-2025.zip"'
            )
            _verify_zip_with_system_tools(
                tmp_path,
                r.content,
                {
                    TAX_INDEX_ENTRY_NAME: (
                        ",".join(TAX_INDEX_CSV_COLUMNS) + "\r\n"
                    ).encode()
                },
            )

        # Add one needs_review doc (0 included): blocked until acknowledged.
        rev = _seed_doc(
            store,
            state="needs_review",
            review_state="pending",
            tax_year=2025,
            tax_year_confirmed=False,
        )
        for query in ("", "?acknowledge_review_gaps=false"):
            blocked = client.get(f"{TAX_URL}/2025/export{query}")
            _assert_error(blocked, 409, "review_gaps_unacknowledged")
            assert "content-disposition" not in blocked.headers

        acked = client.get(f"{TAX_URL}/2025/export?acknowledge_review_gaps=true")
        assert acked.status_code == 200
        _verify_zip_with_system_tools(
            tmp_path,
            acked.content,
            {TAX_INDEX_ENTRY_NAME: (",".join(TAX_INDEX_CSV_COLUMNS) + "\r\n").encode()},
        )

        # Trash needs_review doc and add one unassigned tax_receipt: still blocked!
        store.trash_document(rev.id, expected_version=rev.version)
        _seed_doc(store, tax_year=None, tax_year_confirmed=False)
        for query in ("", "?acknowledge_review_gaps=false"):
            _assert_error(
                client.get(f"{TAX_URL}/2025/export{query}"),
                409,
                "review_gaps_unacknowledged",
            )
        inc = _seed_doc(store, body=PDF_BYTES, tax_year=2025)
        ok = client.get(f"{TAX_URL}/2025/export?acknowledge_review_gaps=true")
        assert ok.status_code == 200
        with zipfile.ZipFile(io.BytesIO(ok.content), "r") as zf:
            assert zf.namelist() == [f"tax_receipt-{inc.id}.pdf", TAX_INDEX_ENTRY_NAME]


# ---------------------------------------------------------------------------
# 2. Safe entry names, traversal rejection, duplicate/collision checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "unsafe_name",
    [
        "",
        ".",
        "..",
        "../evil.pdf",
        "dir/../evil.pdf",
        "/etc/passwd",
        "\\windows\\system32\\cmd.exe",
        "sub/file.pdf",
        "sub\\file.pdf",
        "C:file.pdf",
        ".hidden",
        "a..b.pdf",
        "null\x00.pdf",
        "line\nbreak.pdf",
        "cr\rbreak.pdf",
        "has space.pdf",
        "café.pdf",
        "a" * 129,
    ],
)
def test_zip_entry_name_rejects_traversal_and_unsafe_names(unsafe_name: str):
    with pytest.raises(ValueError):
        validate_zip_entry_name(unsafe_name)
    writer = StreamingZipWriter()
    with pytest.raises(ValueError):
        list(
            writer.stream_bytes(
                unsafe_name,
                b"payload",
                created_at="2026-02-01T00:00:00.000000Z",
            )
        )
    writer.close()


def test_duplicate_and_case_collision_checks_fail_closed(tmp_path: Path):
    writer = StreamingZipWriter()
    ts = "2026-02-01T00:00:00.000000Z"
    doc_name = "tax_receipt-doc_" + "a" * 32 + ".pdf"
    list(writer.stream_bytes(doc_name, b"first", created_at=ts))
    # Exact duplicate rejected.
    with pytest.raises(ValueError, match="duplicate"):
        list(writer.stream_bytes(doc_name, b"second", created_at=ts))
    # Case-insensitive collision (APFS safety) rejected.
    with pytest.raises(ValueError, match="duplicate"):
        list(writer.stream_bytes(doc_name.upper(), b"third", created_at=ts))
    list(writer.stream_bytes(TAX_INDEX_ENTRY_NAME, b"h\r\n", created_at=ts))
    with pytest.raises(ValueError, match="duplicate"):
        list(writer.stream_bytes("Index.CSV", b"h\r\n", created_at=ts))
    list(writer.finish())
    assert writer.is_closed

    # Corrupt doc id / category / mime rejected by safe_tax_entry_name.
    valid_id = "doc_" + "b" * 32
    assert safe_tax_entry_name(valid_id, "tax_receipt", "application/pdf") == (
        f"tax_receipt-{valid_id}.pdf"
    )
    for bad_args in (
        ("../evil", "tax_receipt", "application/pdf"),
        (valid_id, "../evil", "application/pdf"),
        (valid_id, "tax_receipt", "text/html"),
    ):
        with pytest.raises(VaultCorruptionError):
            safe_tax_entry_name(*bad_args)

    # plan_tax_export also detects collisions via _check_entry_name_collisions.
    store, _, _ = _make_ready_store(tmp_path)
    _seed_doc(store, tax_year=2025)
    _seed_doc(store, tax_year=2025)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            documents_tax,
            "safe_tax_entry_name",
            lambda _doc_id, _cat, _mime: "tax_receipt-doc_" + "c" * 32 + ".pdf",
        )
        with pytest.raises(VaultCorruptionError):
            plan_tax_export(store, 2025)

    assert safe_tax_download_filename(2025) == "tax-packet-2025.zip"


# ---------------------------------------------------------------------------
# 3. Streaming ZIP format, CSV schema/escaping/formula defense, all MIMEs
# ---------------------------------------------------------------------------


def test_streamed_zip_all_mimes_embedded_pk_sigs_determinism_and_csv_escaping(
    tmp_path: Path,
):
    store, adapter, db_path = _make_ready_store(tmp_path)

    # Include raw ZIP signature bytes inside payloads to prove stored streaming
    # and data descriptors never confuse Python zipfile, Info-ZIP unzip, or ditto.
    pk_payload = (
        b"%PDF-1.7\n"
        + b"PK\x03\x04fake-localPK\x07\x08fake-descPK\x01\x02fake-cdPK\x05\x06fake-eocd"
        + b"X" * (140 * 1024)
    )
    fixtures = [
        ("application/pdf", pk_payload, 'T4 "2025", Résumé, Inc.', "2026-02-01"),
        ("image/jpeg", JPEG_BYTES, "=CMD|' /C calc'!A0", "2026-02-02"),
        ("image/png", PNG_BYTES, "+2+3 dangerous", "2026-02-03"),
        ("image/webp", WEBP_BYTES, "-1+9 formula", "2026-02-04"),
        ("image/heic", HEIC_BYTES, "@SUM(A1:A2)", "2026-02-05"),
        ("image/heif", HEIF_BYTES, '  =HYPERLINK("http://x")', "2026-02-06"),
    ]
    seeded: list[tuple[str, bytes, str, str, str]] = []
    for idx, (mime, payload, display_name, issue_date) in enumerate(fixtures, start=1):
        created_at = f"2026-02-{idx:02d}T12:34:56.000000Z"
        doc = _seed_doc(
            store,
            body=payload,
            mime=mime,
            source_kind="imessage" if idx % 2 == 0 else "web",
            source_ref=f"{CANARY_SOURCE_REF}-{idx}",
            display_name=display_name,
            issue_date=issue_date,
            tax_year=2025,
            created_at=created_at,
        )
        entry_name = safe_tax_entry_name(doc.id, "tax_receipt", mime)
        seeded.append((entry_name, payload, doc.id, display_name, issue_date))

    # Also test embedded newline quoting directly in stored metadata.
    nl_doc = _seed_doc(
        store,
        body=PDF_BYTES,
        mime="application/pdf",
        display_name="Line 1\nLine 2\r\nLine 3",
        issue_date=None,
        tax_year=2025,
        created_at="2026-02-07T08:00:00.000000Z",
    )
    nl_entry = safe_tax_entry_name(nl_doc.id, "tax_receipt", "application/pdf")
    seeded.append((nl_entry, PDF_BYTES, nl_doc.id, "Line 1\nLine 2\r\nLine 3", ""))

    app = create_app(key_adapter=adapter, db_path=db_path)
    with TestClient(app) as client:
        r1 = client.get(f"{TAX_URL}/2025/export")
        r2 = client.get(f"{TAX_URL}/2025/export")
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.headers["cache-control"] == "no-store"
        assert r1.headers["content-type"] == "application/zip"
        assert (
            r1.headers["content-disposition"]
            == 'attachment; filename="tax-packet-2025.zip"'
        )
        assert r1.headers["x-content-type-options"] == "nosniff"
        assert r1.headers["content-security-policy"] == "sandbox"
        # Byte-for-byte deterministic across repeated downloads!
        assert r1.content == r2.content

    zip_bytes = r1.content
    # Verify raw local file header #1 uses ZIP_STORED + data descriptor (zeroed CRC/sizes).
    sig, ver_need, flags, method, _dt, _dd, crc, comp, uncomp, nlen, elen = (
        struct.unpack("<4sHHHHHIIIHH", zip_bytes[:30])
    )
    assert (sig, ver_need, flags, method, crc, comp, uncomp, elen) == (
        b"PK\x03\x04",
        20,
        0x0808,
        0,
        0,
        0,
        0,
        0,
    )
    assert zip_bytes[30 : 30 + nlen].decode("utf-8") == seeded[0][0]
    # Data descriptor signature sits immediately after entry 0's raw bytes.
    dd_off = 30 + nlen + len(seeded[0][1])
    assert zip_bytes[dd_off : dd_off + 4] == b"PK\x07\x08"

    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        raw_csv = zf.read(TAX_INDEX_ENTRY_NAME)

    # Pure UTF-8 without BOM and RFC-4180 CRLF newlines.
    assert not raw_csv.startswith(b"\xef\xbb\xbf")
    csv_text = raw_csv.decode("utf-8", errors="strict")
    assert csv_text.startswith(",".join(TAX_INDEX_CSV_COLUMNS) + "\r\n")
    assert csv_text.endswith("\r\n")

    rows = list(csv.DictReader(io.StringIO(csv_text, newline="")))
    assert len(rows) == len(seeded)
    assert [row["entry_name"] for row in rows] == [s[0] for s in seeded]
    assert [row["document_id"] for row in rows] == [s[2] for s in seeded]
    assert rows[0]["display_name"] == 'T4 "2025", Résumé, Inc.'
    assert rows[1]["display_name"] == "'=CMD|' /C calc'!A0"
    assert rows[2]["display_name"] == "'+2+3 dangerous"
    assert rows[3]["display_name"] == "'-1+9 formula"
    assert rows[4]["display_name"] == "'@SUM(A1:A2)"
    assert rows[5]["display_name"] == '\'  =HYPERLINK("http://x")'
    assert rows[6]["display_name"] == "Line 1\nLine 2\r\nLine 3"
    assert rows[0]["created_date"] == "2026-02-01"
    assert rows[0]["tax_year"] == "2025"

    # Canaries never appear anywhere in index.csv or zip headers.
    for canary in (CANARY_FILENAME, CANARY_OCR, CANARY_SOURCE_REF, KEY_SEED.decode()):
        assert canary.encode() not in raw_csv
        assert canary.encode() not in zip_bytes

    expected_files = {entry: payload for entry, payload, *_ in seeded}
    expected_files[TAX_INDEX_ENTRY_NAME] = raw_csv
    _verify_zip_with_system_tools(tmp_path, zip_bytes, expected_files)


def test_sanitize_csv_cell_and_writer_edge_cases(tmp_path: Path):
    assert sanitize_csv_cell("") == ""
    assert sanitize_csv_cell("2025-03-15") == "2025-03-15"
    assert sanitize_csv_cell("\t=1+1") == "'\t=1+1"
    assert sanitize_csv_cell("\r=1+1") == "'\r=1+1"
    assert sanitize_csv_cell("\n=1+1") == "'\n=1+1"

    # Empty entry + DOS date clamping (<1980 and >2107) open cleanly.
    writer = StreamingZipWriter(chunk_bytes=16)
    chunks = list(
        writer.stream_bytes("empty.txt", b"", created_at="1975-06-15T10:00:00.000000Z")
    )
    chunks.extend(
        writer.stream_bytes(
            "future.txt",
            b"hello-future-world" * 4,
            created_at="2120-01-01T00:00:00.000000Z",
        )
    )
    chunks.extend(writer.finish())
    _verify_zip_with_system_tools(
        tmp_path,
        b"".join(chunks),
        {"empty.txt": b"", "future.txt": b"hello-future-world" * 4},
    )

    # Central directory and entry caps fail closed.
    tiny_cd = StreamingZipWriter(max_cd_bytes=64)
    with pytest.raises(TaxExportBlockedError) as err_cd:
        list(
            tiny_cd.stream_bytes(
                "tax_receipt-doc_" + "a" * 32 + ".pdf",
                b"abc",
                created_at="2026-02-01T00:00:00.000000Z",
            )
        )
    assert err_cd.value.code == "tax_export_limit_exceeded"
    tiny_cd.close()

    # Large multi-chunk index.csv (> 64 KiB) streams cleanly.
    store, _, _ = _make_ready_store(tmp_path, name="many-csv.db")
    for i in range(450):
        _seed_doc(
            store,
            body=b"%PDF-1.7\n" + str(i).encode(),
            display_name=f"Synthetic Tax Document Entry Number {i:04d} - Acme Holdings Ltd.",
            tax_year=2025,
            created_at=f"2026-02-01T00:{i // 60:02d}:{i % 60:02d}.000000Z",
        )
    plan = plan_tax_export(store, 2025)
    csv_chunks = list(iter_tax_index_csv_chunks(plan.entries))
    assert len(csv_chunks) >= 2
    assert all(len(c) <= 64 * 1024 for c in csv_chunks)
    raw_csv = b"".join(csv_chunks)
    parsed = list(csv.DictReader(io.StringIO(raw_csv.decode("utf-8"), newline="")))
    assert len(parsed) == 450


# ---------------------------------------------------------------------------
# 4. Corruption before start & mid-stream (Nth doc) + concurrent mutation
# ---------------------------------------------------------------------------


def test_corrupted_first_document_fails_closed_before_zip_starts(tmp_path: Path):
    store, adapter, db_path = _make_ready_store(tmp_path)
    doc1 = _seed_doc(store, body=b"%PDF-1.7\nFIRST-DOC\n", tax_year=2025)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "UPDATE documents SET original_ciphertext = zeroblob(ciphertext_size) WHERE id = ?",
            (doc1.id,),
        )
    app = create_app(key_adapter=adapter, db_path=db_path)
    with TestClient(app) as client:
        resp = client.get(f"{TAX_URL}/2025/export")
        _assert_error(resp, 503, "vault_corrupted")
        assert "content-disposition" not in resp.headers
        assert b"PK\x03\x04" not in resp.content


def test_corrupted_nth_document_aborts_before_local_header_and_cleans_up(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.INFO, logger="nm_core")
    store, adapter, db_path = _make_ready_store(tmp_path)
    doc1 = _seed_doc(
        store,
        body=b"%PDF-1.7\nDOC1-OK\n" + b"1" * 1024,
        display_name=CANARY_DISPLAY + "-1",
        tax_year=2025,
        created_at="2026-02-01T00:00:00.000000Z",
    )
    doc2 = _seed_doc(
        store,
        body=b"%PDF-1.7\nDOC2-CORRUPT-CANARY\n" + b"2" * 1024,
        display_name=CANARY_DISPLAY + "-2",
        tax_year=2025,
        created_at="2026-02-02T00:00:00.000000Z",
    )
    doc3 = _seed_doc(
        store,
        body=b"%PDF-1.7\nDOC3-NEVER-REACHED\n" + b"3" * 1024,
        display_name=CANARY_DISPLAY + "-3",
        tax_year=2025,
        created_at="2026-02-03T00:00:00.000000Z",
    )
    # Tamper only doc2's original ciphertext (metadata remains valid).
    with closing(sqlite3.connect(db_path)) as conn, conn:
        raw = conn.execute(
            "SELECT original_ciphertext FROM documents WHERE id = ?", (doc2.id,)
        ).fetchone()[0]
        flipped = bytes([raw[0] ^ 0xFF]) + raw[1:]
        conn.execute(
            "UPDATE documents SET original_ciphertext = ? WHERE id = ?",
            (flipped, doc2.id),
        )

    # A. Direct synchronous generator check (verifies writer state cleanup too).
    plan = plan_tax_export(store, 2025)
    writer = StreamingZipWriter()
    collected = bytearray()
    with pytest.raises(VaultCorruptionError):
        for chunk in iter_tax_zip_bytes(store, plan, writer=writer):
            collected.extend(chunk)
    assert writer.is_closed
    assert writer.entry_count == 0
    assert writer.central_directory_bytes == 0
    partial = bytes(collected)
    assert (
        safe_tax_entry_name(doc1.id, "tax_receipt", "application/pdf").encode()
        in partial
    )
    assert (
        safe_tax_entry_name(doc2.id, "tax_receipt", "application/pdf").encode()
        not in partial
    )
    assert (
        safe_tax_entry_name(doc3.id, "tax_receipt", "application/pdf").encode()
        not in partial
    )
    assert b"DOC2-CORRUPT-CANARY" not in partial
    assert b"DOC3-NEVER-REACHED" not in partial
    assert TAX_INDEX_ENTRY_NAME.encode() not in partial
    assert b"PK\x01\x02" not in partial
    assert b"PK\x05\x06" not in partial
    _assert_zip_rejected_by_tools(tmp_path, partial)

    # B. Full ASGI HTTP streaming check: middleware aborts response without leaking data.
    app = create_app(key_adapter=adapter, db_path=db_path)
    sent: list[dict[str, Any]] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "method": "GET",
        "path": f"{TAX_URL}/2025/export",
        "raw_path": f"{TAX_URL}/2025/export".encode(),
        "headers": [],
        "query_string": b"",
        "scheme": "http",
        "root_path": "",
    }
    with (
        TestClient(app),
        pytest.raises(RuntimeError, match="documents response interrupted"),
    ):
        asyncio.run(asyncio.wait_for(app(scope, receive, send), timeout=5))

    assert sent[0]["status"] == 200
    assert Headers(raw=sent[0]["headers"])["cache-control"] == "no-store"
    http_partial = b"".join(
        m.get("body", b"") for m in sent[1:] if m["type"] == "http.response.body"
    )
    assert (
        safe_tax_entry_name(doc2.id, "tax_receipt", "application/pdf").encode()
        not in http_partial
    )
    assert b"PK\x05\x06" not in http_partial
    assert all(m.get("more_body", True) for m in sent[1:])
    assert not {p.name for p in tmp_path.iterdir()} - {
        "tax.db",
        "tax.db-wal",
        "tax.db-shm",
        "tax.db.worker.lock",
    }
    assert CANARY_DISPLAY not in caplog.text
    assert CANARY_OCR not in caplog.text


@pytest.mark.parametrize("mutation", ["edit", "trash", "purge"])
def test_concurrent_mutation_midstream_aborts_before_local_header(
    tmp_path: Path, mutation: str
):
    store, _, _ = _make_ready_store(tmp_path, name=f"mut-{mutation}.db")
    _seed_doc(
        store,
        body=b"%PDF-1.7\nFIRST\n",
        tax_year=2025,
        created_at="2026-02-01T00:00:00.000000Z",
    )
    doc2 = _seed_doc(
        store,
        body=b"%PDF-1.7\nSECOND\n",
        tax_year=2025,
        created_at="2026-02-02T00:00:00.000000Z",
    )
    plan = plan_tax_export(store, 2025)
    gen = iter_tax_zip_bytes(store, plan)
    emitted = bytearray()
    # Consume doc1 (header + data + descriptor).
    emitted.extend(next(gen))
    emitted.extend(next(gen))
    emitted.extend(next(gen))

    if mutation == "edit":
        store.correct_document(
            doc2.id,
            expected_version=doc2.version,
            correction={"display_name": "Edited midstream"},
        )
        expected_exc: type[Exception] = VersionConflictError
    elif mutation == "trash":
        store.trash_document(doc2.id, expected_version=doc2.version)
        expected_exc = DocumentStateError
    else:
        trashed = store.trash_document(doc2.id, expected_version=doc2.version)
        store.purge_document(
            doc2.id,
            expected_version=trashed.version,
            confirmation=f"purge:{doc2.id}",
        )
        expected_exc = DocumentNotFoundError

    with pytest.raises(expected_exc):
        for chunk in gen:
            emitted.extend(chunk)
    assert (
        safe_tax_entry_name(doc2.id, "tax_receipt", "application/pdf").encode()
        not in emitted
    )
    assert b"PK\x05\x06" not in emitted


# ---------------------------------------------------------------------------
# 5. Disconnect cleanup (ASGI 2.4 OSError + ASGI 2.0 disconnect)
# ---------------------------------------------------------------------------


def test_disconnect_closes_generator_releases_state_and_stops_decrypting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store, adapter, db_path = _make_ready_store(tmp_path)
    doc1 = _seed_doc(
        store,
        body=b"%PDF-1.7\n" + b"A" * (256 * 1024),
        tax_year=2025,
        created_at="2026-02-01T00:00:00.000000Z",
    )
    doc2 = _seed_doc(
        store,
        body=b"%PDF-1.7\n" + b"B" * (256 * 1024),
        tax_year=2025,
        created_at="2026-02-02T00:00:00.000000Z",
    )

    writers: list[StreamingZipWriter] = []
    real_writer_cls = documents_tax.StreamingZipWriter

    def tracking_writer(*args: Any, **kwargs: Any) -> StreamingZipWriter:
        w = real_writer_cls(*args, **kwargs)
        writers.append(w)
        return w

    monkeypatch.setattr(documents_api, "StreamingZipWriter", tracking_writer)

    opened_ids: list[str] = []
    real_open = DocumentStore.open_original_for_version

    def tracking_open(self: DocumentStore, doc_id: str, **kwargs: Any) -> bytes:
        opened_ids.append(doc_id)
        return real_open(self, doc_id, **kwargs)

    monkeypatch.setattr(DocumentStore, "open_original_for_version", tracking_open)

    app = create_app(key_adapter=adapter, db_path=db_path)
    sent: list[dict[str, Any]] = []

    async def receive():
        pytest.fail("ASGI 2.4 stream does not read the request")

    async def send(message: dict[str, Any]):
        sent.append(message)
        if message["type"] == "http.response.body" and len(sent) >= 3:
            raise OSError("synthetic client disconnect")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "method": "GET",
        "path": f"{TAX_URL}/2025/export",
        "raw_path": f"{TAX_URL}/2025/export".encode(),
        "headers": [],
        "query_string": b"",
        "scheme": "http",
        "root_path": "",
    }
    with TestClient(app):
        asyncio.run(asyncio.wait_for(app(scope, receive, send), timeout=5))

    assert sent[0]["status"] == 200
    assert Headers(raw=sent[0]["headers"])["cache-control"] == "no-store"
    # Writer was deterministically closed immediately before returning (no GC wait).
    assert len(writers) == 1
    assert writers[0].is_closed is True
    assert writers[0].entry_count == 0
    assert writers[0].central_directory_bytes == 0
    # Second document was never decrypted after disconnect.
    assert opened_ids == [doc1.id]
    assert doc2.id not in opened_ids
    # Zero temp files left behind.
    assert not {p.name for p in tmp_path.iterdir()} - {
        "tax.db",
        "tax.db-wal",
        "tax.db-shm",
        "tax.db.worker.lock",
    }


def test_disconnect_asgi_2_0_cancels_and_frees_generator_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store, adapter, db_path = _make_ready_store(tmp_path)
    _seed_doc(
        store,
        body=b"%PDF-1.7\n" + b"Z" * (256 * 1024),
        tax_year=2025,
        created_at="2026-02-01T00:00:00.000000Z",
    )
    _seed_doc(
        store,
        body=b"%PDF-1.7\n" + b"Y" * (256 * 1024),
        tax_year=2025,
        created_at="2026-02-02T00:00:00.000000Z",
    )

    writers: list[StreamingZipWriter] = []
    real_writer_cls = documents_tax.StreamingZipWriter

    def tracking_writer(*args: Any, **kwargs: Any) -> StreamingZipWriter:
        w = real_writer_cls(*args, **kwargs)
        writers.append(w)
        return w

    monkeypatch.setattr(documents_api, "StreamingZipWriter", tracking_writer)

    app = create_app(key_adapter=adapter, db_path=db_path)

    async def run() -> None:
        disconnect_ready = asyncio.Event()
        sent_bodies = 0

        async def receive():
            await disconnect_ready.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]):
            nonlocal sent_bodies
            if message["type"] == "http.response.body":
                sent_bodies += 1
                if sent_bodies == 1:
                    disconnect_ready.set()
                    await asyncio.sleep(0.05)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.0"},
            "method": "GET",
            "path": f"{TAX_URL}/2025/export",
            "raw_path": f"{TAX_URL}/2025/export".encode(),
            "headers": [],
            "query_string": b"",
            "scheme": "http",
            "root_path": "",
        }
        await asyncio.wait_for(app(scope, receive, send), timeout=5)

    with TestClient(app):
        asyncio.run(run())
    assert len(writers) == 1
    assert writers[0].is_closed is True
    assert writers[0].entry_count == 0


# ---------------------------------------------------------------------------
# 6. Memory upper-bound (one <= 25 MiB original at a time) & export caps
# ---------------------------------------------------------------------------


def test_streaming_memory_upper_bound_does_not_accumulate_plaintext(tmp_path: Path):
    """Stream 6 x 4 MiB (= 24 MiB) and prove peak heap stays bounded to ~1 original."""
    store, _, _ = _make_ready_store(tmp_path)
    doc_size = 4 * 1024 * 1024
    doc_count = 6
    expected_hashes: dict[str, int] = {}

    for idx in range(doc_count):
        payload = (f"%PDF-1.7\nDOC-{idx}\n".encode() + bytes([idx + 1]) * doc_size)[
            :doc_size
        ]
        doc = _seed_doc(
            store,
            body=payload,
            tax_year=2025,
            created_at=f"2026-02-{idx + 1:02d}T00:00:00.000000Z",
        )
        expected_hashes[
            safe_tax_entry_name(doc.id, "tax_receipt", "application/pdf")
        ] = len(payload)
        del payload

    plan = plan_tax_export(store, 2025)
    assert len(plan.entries) == doc_count

    # Track live decrypted objects via weakref-able wrapper? Instead measure real
    # tracemalloc peak during streaming while discarding chunks (like a network socket).
    gc.collect()
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        total_streamed = 0
        max_chunk = 0
        for chunk in iter_tax_zip_bytes(store, plan):
            total_streamed += len(chunk)
            max_chunk = max(max_chunk, len(chunk))
            del chunk
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert total_streamed > doc_count * doc_size
    assert max_chunk <= 64 * 1024
    # Peak Python heap must be strictly below 3x single document size (i.e. < 12 MiB),
    # far less than accumulating all 6 x 4 MiB = 24 MiB of decrypted originals!
    assert peak < 3 * doc_size, (
        f"peak traced memory {peak} accumulated multiple originals"
    )


def test_single_max_25mib_original_streams_cleanly(tmp_path: Path):
    """Exact 25 MiB upper-bound original streams end-to-end and passes ZIP verification."""
    store, _, _ = _make_ready_store(tmp_path, name="max25.db")
    header = b"%PDF-1.7\nMAX-25MIB-TEST\n"
    payload = header + (b"M" * (MAX_DOCUMENT_BYTES - len(header)))
    assert len(payload) == MAX_DOCUMENT_BYTES
    doc = _seed_doc(store, body=payload, tax_year=2025)
    entry_name = safe_tax_entry_name(doc.id, "tax_receipt", "application/pdf")

    plan = plan_tax_export(store, 2025)
    # Stream directly into a scratch file in tmp_path only to feed zipfile without
    # doubling 25 MiB unnecessarily, then delete immediately.
    archive_path = tmp_path / "verify-25m.zip"
    try:
        with archive_path.open("wb") as fh:
            for chunk in iter_tax_zip_bytes(store, plan):
                assert len(chunk) <= 64 * 1024
                fh.write(chunk)
        with zipfile.ZipFile(archive_path, "r") as zf:
            assert zf.testzip() is None
            info = zf.getinfo(entry_name)
            assert info.file_size == MAX_DOCUMENT_BYTES
            assert info.compress_type == zipfile.ZIP_STORED
            assert zf.read(entry_name) == payload
    finally:
        archive_path.unlink(missing_ok=True)


def test_export_caps_fail_closed_before_streaming(tmp_path: Path):
    store, _, _ = _make_ready_store(tmp_path)
    for i in range(3):
        _seed_doc(store, body=b"%PDF-1.7\n" + b"X" * 1024, tax_year=2025)

    with pytest.raises(TaxExportBlockedError) as err_docs:
        plan_tax_export(store, 2025, max_documents=2)
    assert err_docs.value.code == "tax_export_limit_exceeded"

    with pytest.raises(TaxExportBlockedError) as err_bytes:
        plan_tax_export(store, 2025, max_total_bytes=1024)
    assert err_bytes.value.code == "tax_export_limit_exceeded"

    with pytest.raises(TaxExportBlockedError) as err_scan:
        plan_tax_export(store, 2025, max_scan_rows=2)
    assert err_scan.value.code == "tax_export_limit_exceeded"

    with pytest.raises(TaxExportBlockedError) as err_cd:
        plan_tax_export(store, 2025, max_cd_bytes=64)
    assert err_cd.value.code == "tax_export_limit_exceeded"


def _make_bulk_tax_metadata(
    *,
    display_name: str,
    tax_year: int | None,
    tax_year_confirmed: bool,
    needs_review: bool,
) -> dict[str, Any]:
    return {
        "display_name": display_name,
        "original_filename": CANARY_FILENAME,
        "category": "tax_receipt",
        "issue_date": "2026-02-10",
        "expiry_date": None,
        "tax_year": tax_year,
        "tags": ["synthetic-tax"],
        "reminders_enabled": True,
        "needs_review": needs_review,
        "reasons": ["low_ocr_confidence"] if needs_review else [],
        "candidates": [],
        "confirmations": {
            "category": True,
            "issue_date": True,
            "expiry_date": False,
            "tax_year": tax_year_confirmed,
        },
    }


def _bulk_insert_encrypted_tax_docs(
    store: DocumentStore,
    db_path: Path,
    specs: list[tuple[str, str, str, str, str | None, dict[str, Any], str]],
) -> None:
    cipher = store._cipher
    assert cipher is not None
    rows: list[tuple[Any, ...]] = []
    for doc_id, state, review_state, created_at, deleted_at, metadata, text in specs:
        sealed = cipher.seal_document(
            doc_id=doc_id,
            version=1,
            original=PDF_BYTES,
            metadata=metadata,
            text=text,
        )
        assert sealed.text is not None
        rows.append(
            (
                doc_id,
                state,
                review_state,
                created_at,
                created_at,
                deleted_at,
                1,
                "web",
                None,
                "application/pdf",
                len(sealed.original.ciphertext),
                sealed.wrapped_dek.ciphertext,
                sealed.wrapped_dek.nonce,
                sealed.original.nonce,
                sealed.original.ciphertext,
                sealed.metadata.nonce,
                sealed.metadata.ciphertext,
                sealed.text.nonce,
                sealed.text.ciphertext,
                None,
            )
        )
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.executemany(
            """
            INSERT INTO documents (
                id, state, review_state, created_at, updated_at, deleted_at,
                version, source_kind, source_digest, mime, ciphertext_size,
                wrapped_dek, wrap_nonce, original_nonce, original_ciphertext,
                metadata_nonce, metadata_ciphertext, text_nonce, text_ciphertext,
                last_error_code
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )


def _build_over_5000_tax_specs() -> tuple[
    list[tuple[str, str, str, str, str | None, dict[str, Any], str]],
    list[str],
    list[str],
    list[str],
]:
    ocr_pad = (
        "SYNTHETIC-BULK-OCR " * 110
    )  # ~2 KiB encrypted OCR per row (~10 MiB total)
    meta_2024 = _make_bulk_tax_metadata(
        display_name="2024 Prior Slip",
        tax_year=2024,
        tax_year_confirmed=True,
        needs_review=False,
    )
    meta_inc = _make_bulk_tax_metadata(
        display_name="2025 Confirmed Slip",
        tax_year=2025,
        tax_year_confirmed=True,
        needs_review=False,
    )
    meta_rev = _make_bulk_tax_metadata(
        display_name="2025 Late Review Gap",
        tax_year=2025,
        tax_year_confirmed=False,
        needs_review=True,
    )
    meta_un = _make_bulk_tax_metadata(
        display_name="Late Unassigned Slip",
        tax_year=None,
        tax_year_confirmed=False,
        needs_review=False,
    )
    specs: list[tuple[str, str, str, str, str | None, dict[str, Any], str]] = []
    first_five_included: list[str] = []
    late_review_ids: list[str] = []
    late_unassigned_ids: list[str] = []

    # 2,500 other-year docs + 2,500 included 2025 docs = 5,000 rows (with shared timestamps
    # spanning 64-row keyset batch boundaries).
    for idx in range(2_500):
        doc_id = f"doc_{idx:032x}"
        ts = f"2026-01-01T00:{idx // 128:02d}:00.000000Z"
        specs.append((doc_id, "ready", "none", ts, None, meta_2024, ocr_pad))
    for idx in range(2_500, 5_000):
        doc_id = f"doc_{idx:032x}"
        ts = f"2026-02-01T00:{(idx - 2_500) // 128:02d}:00.000000Z"
        specs.append((doc_id, "ready", "none", ts, None, meta_inc, ocr_pad))
        if len(first_five_included) < 5:
            first_five_included.append(doc_id)

    # 10 active rows strictly beyond MAX_TAX_SCAN_ROWS (5,000): 5 included, 3 review, 2 unassigned.
    for idx in range(5_000, 5_005):
        doc_id = f"doc_{idx:032x}"
        specs.append(
            (
                doc_id,
                "ready",
                "none",
                "2026-03-01T00:00:00.000000Z",
                None,
                meta_inc,
                ocr_pad,
            )
        )
    for idx in range(5_005, 5_008):
        doc_id = f"doc_{idx:032x}"
        late_review_ids.append(doc_id)
        specs.append(
            (
                doc_id,
                "needs_review",
                "pending",
                "2026-03-02T00:00:00.000000Z",
                None,
                meta_rev,
                ocr_pad,
            )
        )
    for idx in range(5_008, 5_010):
        doc_id = f"doc_{idx:032x}"
        late_unassigned_ids.append(doc_id)
        specs.append(
            (
                doc_id,
                "ready",
                "none",
                "2026-03-03T00:00:00.000000Z",
                None,
                meta_un,
                ocr_pad,
            )
        )
    # 5 trashed 2025 rows must be excluded from exact counts.
    for idx in range(5_010, 5_015):
        doc_id = f"doc_{idx:032x}"
        specs.append(
            (
                doc_id,
                "ready",
                "none",
                "2026-03-04T00:00:00.000000Z",
                "2026-03-05T00:00:00.000000Z",
                meta_inc,
                ocr_pad,
            )
        )
    return specs, first_five_included, late_review_ids, late_unassigned_ids


def test_tax_summary_scans_beyond_5000_active_docs_with_exact_counts_and_bounded_memory(
    tmp_path: Path,
):
    store, adapter, db_path = _make_ready_store(tmp_path, name="over-5000.db")
    specs, first_five_included, late_review_ids, late_unassigned_ids = (
        _build_over_5000_tax_specs()
    )
    assert MAX_TAX_SCAN_ROWS == 5_000
    _bulk_insert_encrypted_tax_docs(store, db_path, specs)

    # 1. Public HTTP interface returns exact counts past 5,000 rows with bounded payloads.
    app = create_app(key_adapter=adapter, db_path=db_path)
    with TestClient(app) as client:
        resp = client.get(f"{TAX_URL}/2025?limit=5")
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-store"
        body = resp.json()
        assert body["counts"] == {"included": 2_505, "needs_review": 3, "unassigned": 2}
        assert body["has_review_gaps"] is True
        assert body["export_requires_acknowledgement"] is True
        assert body["limit"] == 5
        assert [row["id"] for row in body["included"]] == first_five_included
        assert [row["id"] for row in body["needs_review"]] == late_review_ids
        assert [row["id"] for row in body["unassigned"]] == late_unassigned_ids
        assert body["truncated"] == {
            "included": True,
            "needs_review": False,
            "unassigned": False,
            "scan": False,
        }

        # Export still fails explicitly beyond MAX_TAX_SCAN_ROWS.
        export_resp = client.get(f"{TAX_URL}/2025/export?acknowledge_review_gaps=true")
        _assert_error(export_resp, 409, "tax_export_limit_exceeded")

    # 2. Public Python interface keeps peak heap tightly bounded across >5,000 rows & ~10 MiB OCR.
    gc.collect()
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        summary = build_tax_year_summary(store, 2025, limit=5)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert summary.counts.included == 2_505
    assert summary.counts.needs_review == 3
    assert summary.counts.unassigned == 2
    assert summary.counts.scan_truncated is False
    assert len(summary.included) == 5
    assert len(summary.needs_review) == 3
    assert len(summary.unassigned) == 2
    assert peak < 4 * 1024 * 1024, (
        f"summary scan peak memory {peak} was not bounded across >5,000 rows"
    )

    # 3. Corruption strictly beyond row 5,000 still fails closed with 503 vault_corrupted.
    with closing(sqlite3.connect(db_path)) as conn, conn:
        raw = conn.execute(
            "SELECT metadata_ciphertext FROM documents WHERE id = ?",
            (late_review_ids[0],),
        ).fetchone()[0]
        conn.execute(
            "UPDATE documents SET metadata_ciphertext = ? WHERE id = ?",
            (bytes([raw[0] ^ 0xFF]) + raw[1:], late_review_ids[0]),
        )
    with TestClient(app) as client:
        _assert_error(client.get(f"{TAX_URL}/2025?limit=5"), 503, "vault_corrupted")


def _assert_finish_rejects_1016_over_1000(
    entry_name: str,
    payload: bytes,
    index_bytes: bytes,
    *,
    created_at: str,
    chunk_bytes: int | None = None,
) -> None:
    writer = StreamingZipWriter(max_archive_bytes=1_000, chunk_bytes=chunk_bytes)
    pre_finish = bytearray()
    for chunk in writer.stream_bytes(entry_name, payload, created_at=created_at):
        pre_finish.extend(chunk)
    for chunk in writer.stream_bytes(
        TAX_INDEX_ENTRY_NAME, index_bytes, created_at="2025-12-31T00:00:00.000000Z"
    ):
        pre_finish.extend(chunk)
    assert len(pre_finish) == 841
    assert writer.bytes_written == 841

    trailer = bytearray()
    with pytest.raises(TaxExportBlockedError) as err:
        for chunk in writer.finish():
            trailer.extend(chunk)
    assert err.value.code == "tax_export_limit_exceeded"
    assert trailer == b""
    assert writer.bytes_written == 841
    assert writer.is_closed is True
    assert writer.entry_count == 0
    assert writer.central_directory_bytes == 0


def test_complete_zip_bound_preflight_1016_over_1000_and_finish_advance_offset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Regression: 424-byte doc produces exact 1,016-byte complete ZIP (> 1,000 limit).

    Prior code passed preflight (424 <= 1,000), streamed 841 pre-finish bytes, and
    bypassed `_advance_offset` in `finish()` to emit 1,016 > 1,000 bytes. New code
    refuses before streaming and also enforces `finish()` via `_advance_offset`.
    """
    store, adapter, db_path = _make_ready_store(tmp_path, name="bound-1016.db")
    payload = b"%PDF-1.7\n" + b"X" * 415  # 424 bytes plaintext
    assert len(payload) == 424
    created_at = "2026-02-01T10:00:00.000000Z"
    doc = _seed_doc(
        store,
        body=payload,
        display_name="2025 T4",
        issue_date="2026-02-10",
        tax_year=2025,
        created_at=created_at,
    )

    unrestricted_plan = plan_tax_export(store, 2025)
    breakdown = calculate_tax_zip_size(unrestricted_plan.entries)
    assert breakdown.index_csv_bytes == 264
    assert breakdown.central_directory_offset == 841
    assert breakdown.central_directory_bytes == 153
    assert breakdown.total_archive_bytes == 1_016
    assert unrestricted_plan.estimated_total_bytes == 1_016
    assert unrestricted_plan.index_csv_bytes == 264
    assert unrestricted_plan.central_directory_bytes == 153

    full_zip = b"".join(iter_tax_zip_bytes(store, unrestricted_plan))
    assert len(full_zip) == 1_016

    # 1. Preflight refuses at 1,000 before opening any original or starting HTTP stream.
    with pytest.raises(TaxExportBlockedError) as err_plan:
        plan_tax_export(store, 2025, max_total_bytes=1_000)
    assert err_plan.value.code == "tax_export_limit_exceeded"

    opened_ids: list[str] = []
    real_open = DocumentStore.open_original_for_version

    def tracking_open(self: DocumentStore, doc_id: str, **kwargs: Any) -> bytes:
        opened_ids.append(doc_id)
        return real_open(self, doc_id, **kwargs)

    monkeypatch.setattr(documents_tax, "MAX_TAX_EXPORT_BYTES", 1_000)
    monkeypatch.setattr(DocumentStore, "open_original_for_version", tracking_open)
    app = create_app(key_adapter=adapter, db_path=db_path)
    with TestClient(app) as client:
        refused = client.get(f"{TAX_URL}/2025/export")
        _assert_error(refused, 409, "tax_export_limit_exceeded")
        assert "content-disposition" not in refused.headers
        assert b"PK\x03\x04" not in refused.content
        assert opened_ids == []

    # 2. Direct StreamingZipWriter (bypassing preflight) still fails closed in finish().
    entry_name = safe_tax_entry_name(doc.id, "tax_receipt", "application/pdf")
    index_bytes = b"".join(iter_tax_index_csv_chunks(unrestricted_plan.entries))
    assert len(index_bytes) == 264
    _assert_finish_rejects_1016_over_1000(
        entry_name, payload, index_bytes, created_at=created_at
    )
    _assert_finish_rejects_1016_over_1000(
        entry_name, payload, index_bytes, created_at=created_at, chunk_bytes=64
    )

    # 3. Verify finish() routes every emitted trailer chunk through `_advance_offset`.
    advance_calls: list[tuple[int, int]] = []
    real_advance = StreamingZipWriter._advance_offset

    def tracking_advance(
        self: StreamingZipWriter, delta: int, *, reserve: int = 0
    ) -> None:
        advance_calls.append((delta, reserve))
        real_advance(self, delta, reserve=reserve)

    monkeypatch.setattr(StreamingZipWriter, "_advance_offset", tracking_advance)
    exact_writer = StreamingZipWriter(max_archive_bytes=1_016, chunk_bytes=64)
    chunks = list(exact_writer.stream_bytes(entry_name, payload, created_at=created_at))
    chunks.extend(
        exact_writer.stream_bytes(
            TAX_INDEX_ENTRY_NAME,
            index_bytes,
            created_at="2025-12-31T00:00:00.000000Z",
        )
    )
    calls_before_finish = len(advance_calls)
    chunks.extend(exact_writer.finish())
    finish_calls = advance_calls[calls_before_finish:]
    assert finish_calls[0] == (0, 175)
    assert sum(delta for delta, _ in finish_calls) == 175
    assert exact_writer.bytes_written == 1_016
    assert len(b"".join(chunks)) == 1_016


def test_complete_zip_near_bound_success_and_deterministic_index_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Case 1: Empty year (0 docs, index.csv header-only = 116 bytes, complete ZIP = 248 bytes).
    empty_store, empty_adapter, empty_db = _make_ready_store(
        tmp_path, name="empty-bound.db"
    )
    empty_plan = plan_tax_export(empty_store, 2025)
    assert empty_plan.index_csv_bytes == 116
    assert empty_plan.central_directory_bytes == 55
    assert empty_plan.estimated_total_bytes == 248

    empty_app = create_app(key_adapter=empty_adapter, db_path=empty_db)
    with TestClient(empty_app) as client:
        monkeypatch.setattr(documents_tax, "MAX_TAX_EXPORT_BYTES", 247)
        _assert_error(
            client.get(f"{TAX_URL}/2025/export"), 409, "tax_export_limit_exceeded"
        )
        monkeypatch.setattr(documents_tax, "MAX_TAX_EXPORT_BYTES", 248)
        ok_empty = client.get(f"{TAX_URL}/2025/export")
        assert ok_empty.status_code == 200
        assert len(ok_empty.content) == 248
        _verify_zip_with_system_tools(
            tmp_path,
            ok_empty.content,
            {TAX_INDEX_ENTRY_NAME: (",".join(TAX_INDEX_CSV_COLUMNS) + "\r\n").encode()},
        )

    # Case 2: Exact 1,000-byte near-bound success (408-byte PDF -> total = 1,000) vs 999 refusal.
    near_store, near_adapter, near_db = _make_ready_store(tmp_path, name="near-1000.db")
    near_payload = b"%PDF-1.7\n" + b"N" * 399  # 408 bytes plaintext
    near_doc = _seed_doc(
        near_store,
        body=near_payload,
        display_name="2025 T4",
        issue_date="2026-02-10",
        tax_year=2025,
        created_at="2026-02-01T10:00:00.000000Z",
    )
    near_plan = plan_tax_export(near_store, 2025, max_total_bytes=1_000)
    assert near_plan.estimated_total_bytes == 1_000
    near_app = create_app(key_adapter=near_adapter, db_path=near_db)
    with TestClient(near_app) as client:
        monkeypatch.setattr(documents_tax, "MAX_TAX_EXPORT_BYTES", 999)
        _assert_error(
            client.get(f"{TAX_URL}/2025/export"), 409, "tax_export_limit_exceeded"
        )
        monkeypatch.setattr(documents_tax, "MAX_TAX_EXPORT_BYTES", 1_000)
        ok_near = client.get(f"{TAX_URL}/2025/export")
        assert ok_near.status_code == 200
        assert len(ok_near.content) == 1_000
        expected_csv = b"".join(iter_tax_index_csv_chunks(near_plan.entries))
        _verify_zip_with_system_tools(
            tmp_path,
            ok_near.content,
            {
                safe_tax_entry_name(
                    near_doc.id, "tax_receipt", "application/pdf"
                ): near_payload,
                TAX_INDEX_ENTRY_NAME: expected_csv,
            },
        )

    # Case 3: Deterministic index.csv with UTF-8, quoting, newlines, formula prefix, varied MIMEs.
    idx_store, idx_adapter, idx_db = _make_ready_store(tmp_path, name="index-det.db")
    doc_utf8 = _seed_doc(
        idx_store,
        body=WEBP_BYTES,
        mime="image/webp",
        display_name='Café "2025", 日本語\nLine 2',
        tax_year=2025,
        created_at="2026-02-01T00:00:00.000000Z",
    )
    doc_formula = _seed_doc(
        idx_store,
        body=PDF_BYTES,
        mime="application/pdf",
        display_name="=SUM(A1:A2)",
        tax_year=2025,
        created_at="2026-02-02T00:00:00.000000Z",
    )
    monkeypatch.setattr(documents_tax, "MAX_TAX_EXPORT_BYTES", MAX_TAX_EXPORT_BYTES)
    idx_plan = plan_tax_export(idx_store, 2025)
    raw_idx_csv = b"".join(iter_tax_index_csv_chunks(idx_plan.entries))
    assert calculate_tax_index_csv_bytes(idx_plan.entries) == len(raw_idx_csv)
    assert idx_plan.index_csv_bytes == len(raw_idx_csv)
    exact_idx_total = idx_plan.estimated_total_bytes

    idx_app = create_app(key_adapter=idx_adapter, db_path=idx_db)
    with TestClient(idx_app) as client:
        monkeypatch.setattr(documents_tax, "MAX_TAX_EXPORT_BYTES", exact_idx_total - 1)
        _assert_error(
            client.get(f"{TAX_URL}/2025/export"), 409, "tax_export_limit_exceeded"
        )
        monkeypatch.setattr(documents_tax, "MAX_TAX_EXPORT_BYTES", exact_idx_total)
        ok_idx = client.get(f"{TAX_URL}/2025/export")
        assert ok_idx.status_code == 200
        assert len(ok_idx.content) == exact_idx_total
        _verify_zip_with_system_tools(
            tmp_path,
            ok_idx.content,
            {
                safe_tax_entry_name(
                    doc_utf8.id, "tax_receipt", "image/webp"
                ): WEBP_BYTES,
                safe_tax_entry_name(
                    doc_formula.id, "tax_receipt", "application/pdf"
                ): PDF_BYTES,
                TAX_INDEX_ENTRY_NAME: raw_idx_csv,
            },
        )

        # Adding 1 byte to display_name (same original bytes) flips exact_idx_total to 409.
        idx_store.correct_document(
            doc_formula.id,
            expected_version=doc_formula.version,
            correction={"display_name": "=SUM(A1:A2)!"},
        )
        _assert_error(
            client.get(f"{TAX_URL}/2025/export"), 409, "tax_export_limit_exceeded"
        )
        monkeypatch.setattr(documents_tax, "MAX_TAX_EXPORT_BYTES", exact_idx_total + 1)
        ok_plus_one = client.get(f"{TAX_URL}/2025/export")
        assert ok_plus_one.status_code == 200
        assert len(ok_plus_one.content) == exact_idx_total + 1


def test_complete_zip_2gib_default_boundary_includes_overhead_and_index():
    """Plaintext totaling exact 2 GiB fails closed once ZIP overhead and index.csv are included."""
    full_chunks = MAX_TAX_EXPORT_BYTES // MAX_DOCUMENT_BYTES  # 81 x 25 MiB
    rem_bytes = MAX_TAX_EXPORT_BYTES - full_chunks * MAX_DOCUMENT_BYTES

    def _entry(idx: int, size: int) -> TaxExportEntry:
        doc_id = f"doc_{idx:032x}"
        return TaxExportEntry(
            entry_name=f"tax_receipt-{doc_id}.pdf",
            document_id=doc_id,
            version=1,
            mime="application/pdf",
            estimated_plaintext_bytes=size,
            category="tax_receipt",
            display_name=f"2025 Slip {idx:03d}",
            issue_date="2026-02-10",
            expiry_date=None,
            tax_year=2025,
            review_state="none",
            source_kind="web",
            created_at="2026-02-01T00:00:00.000000Z",
            created_date="2026-02-01",
        )

    base_entries = [_entry(i, MAX_DOCUMENT_BYTES) for i in range(full_chunks)]
    entries_exact_plaintext = [*base_entries, _entry(full_chunks, rem_bytes)]
    assert (
        sum(e.estimated_plaintext_bytes for e in entries_exact_plaintext)
        == MAX_TAX_EXPORT_BYTES
    )

    size_over = calculate_tax_zip_size(entries_exact_plaintext)
    overhead = size_over.total_archive_bytes - MAX_TAX_EXPORT_BYTES
    assert overhead > 0
    with pytest.raises(TaxExportBlockedError) as err_over:
        documents_tax._check_export_size_bounds(
            entry_count=len(entries_exact_plaintext) + 1,
            size=size_over,
            max_total_bytes=MAX_TAX_EXPORT_BYTES,
            max_cd_bytes=documents_tax.MAX_CENTRAL_DIRECTORY_BYTES,
        )
    assert err_over.value.code == "tax_export_limit_exceeded"

    # Trim last entry by exact overhead -> fits exact 2 GiB; +1 byte refuses.
    entries_exact_2gib = [*base_entries, _entry(full_chunks, rem_bytes - overhead)]
    size_exact = calculate_tax_zip_size(entries_exact_2gib)
    assert size_exact.total_archive_bytes == MAX_TAX_EXPORT_BYTES
    documents_tax._check_export_size_bounds(
        entry_count=len(entries_exact_2gib) + 1,
        size=size_exact,
        max_total_bytes=MAX_TAX_EXPORT_BYTES,
        max_cd_bytes=documents_tax.MAX_CENTRAL_DIRECTORY_BYTES,
    )

    entries_plus_one = [*base_entries, _entry(full_chunks, rem_bytes - overhead + 1)]
    size_plus_one = calculate_tax_zip_size(entries_plus_one)
    assert size_plus_one.total_archive_bytes == MAX_TAX_EXPORT_BYTES + 1
    with pytest.raises(TaxExportBlockedError) as err_plus_one:
        documents_tax._check_export_size_bounds(
            entry_count=len(entries_plus_one) + 1,
            size=size_plus_one,
            max_total_bytes=MAX_TAX_EXPORT_BYTES,
            max_cd_bytes=documents_tax.MAX_CENTRAL_DIRECTORY_BYTES,
        )
    assert err_plus_one.value.code == "tax_export_limit_exceeded"


# ---------------------------------------------------------------------------
# 7. Annual prior-year tax event: idempotency, outage retry, watcher, upgrade
# ---------------------------------------------------------------------------


def test_prior_tax_year_date_boundary_and_empty_vault_behavior(tmp_path: Path):
    assert target_prior_tax_year(date(2027, 1, 1)) is None
    assert target_prior_tax_year(date(2027, 1, 31)) is None
    assert target_prior_tax_year(date(2027, 2, 1)) == 2026
    assert target_prior_tax_year(date(2027, 12, 31)) == 2026
    assert target_prior_tax_year(date(1970, 6, 1)) is None
    with pytest.raises(ValueError):
        target_prior_tax_year(datetime(2027, 2, 1, tzinfo=UTC))  # type: ignore[arg-type]

    store, _, _ = _make_ready_store(tmp_path)
    # Seed 2026 tax receipt + passport; before Feb 1 nothing emits.
    _seed_doc(store, tax_year=2026)
    _seed_doc(
        store,
        category="passport",
        tax_year=None,
        tax_year_confirmed=False,
        expiry_date="2030-05-01",
        expiry_confirmed=True,
    )
    activity = FakeActivityClient()
    res_jan = scan_reminders(
        store, activity_client=activity, now=datetime(2027, 1, 31, 23, 0, tzinfo=UTC)
    )
    assert res_jan.emitted_tax == 0
    assert activity.calls == []
    assert store.get_tax_reminder_receipt(2026) is None

    # Vault with only non-tax docs emits nothing even on Feb 15.
    non_tax_store, _, _ = _make_ready_store(tmp_path, name="non-tax.db")
    _seed_doc(
        non_tax_store,
        category="passport",
        tax_year=None,
        tax_year_confirmed=False,
        expiry_date="2030-05-01",
        expiry_confirmed=True,
    )
    res_none = scan_tax_packet_due(
        non_tax_store,
        activity_client=activity,
        now=datetime(2027, 2, 15, 9, 0, tzinfo=UTC),
    )
    assert res_none.emitted is False
    assert non_tax_store.get_tax_reminder_receipt(2026) is None
    assert activity.calls == []


def test_annual_tax_event_idempotent_outage_retry_duplicate_and_next_year(
    tmp_path: Path,
):
    store, _, _ = _make_ready_store(tmp_path)
    _seed_doc(store, display_name=CANARY_DISPLAY, tax_year=2026)
    _seed_doc(store, display_name=CANARY_DISPLAY + "-2", tax_year=2026)
    _seed_doc(
        store,
        display_name=CANARY_DISPLAY + "-rev",
        state="needs_review",
        review_state="pending",
        tax_year=2026,
        tax_year_confirmed=False,
    )
    _seed_doc(
        store,
        display_name=CANARY_DISPLAY + "-un",
        tax_year=None,
        tax_year_confirmed=False,
    )

    activity = FakeActivityClient()
    feb_1 = datetime(2027, 2, 1, 9, 0, 0, tzinfo=UTC)

    # 1. Activity outage: commits NO receipt; retries on next scan!
    for err in (
        ActivityUnavailableError("activity_unreachable", retryable=True),
        OSError("connection refused"),
        ActivityUnavailableError("activity_http_error", retryable=False),
    ):
        activity.fail_next.append(err)
        outage = scan_reminders(store, activity_client=activity, now=feb_1)
        assert outage.emitted_tax == 0
        assert outage.activity_errors == 1
        assert store.get_tax_reminder_receipt(2026) is None

    # 2. Recovery: emits exact one tax:2026 event and commits receipt!
    ok = scan_reminders(store, activity_client=activity, now=feb_1)
    assert ok.emitted_tax == 1
    assert ok.emitted_total == 1
    assert ok.activity_errors == 0
    assert len(activity.stored) == 1
    ev = activity.stored[0]
    assert ev["source"] == "documents"
    assert ev["kind"] == EVENT_KIND_TAX_PACKET_DUE
    assert ev["title"] == TITLE_TAX_PACKET_DUE
    assert ev["external_id"] == "tax:2026"
    assert ev["extra"] == {
        "tax_year": 2026,
        "included_count": 2,
        "needs_review_count": 1,
        "unassigned_count": 1,
    }
    serialized = json.dumps(ev)
    assert redact_secrets(serialized) == serialized
    for canary in (CANARY_DISPLAY, CANARY_FILENAME, CANARY_OCR, KEY_SEED.decode()):
        assert canary not in serialized

    receipt = store.get_tax_reminder_receipt(2026)
    assert receipt is not None
    assert receipt.tax_year == 2026
    assert receipt.event_external_id == "tax:2026"

    # 3. Repeated scans across the year make ZERO outbound activity calls.
    calls_before = len(activity.calls)
    for dt in (
        datetime(2027, 2, 1, 10, 0, tzinfo=UTC),
        datetime(2027, 4, 15, 12, 0, tzinfo=UTC),
        datetime(2027, 12, 31, 23, 0, tzinfo=UTC),
    ):
        repeat = scan_reminders(store, activity_client=activity, now=dt)
        assert repeat.emitted_total == 0
        assert repeat.activity_errors == 0
    assert len(activity.calls) == calls_before

    # 4. Following year (2028-02-01) emits tax:2027 once.
    _seed_doc(store, tax_year=2027)
    res_2028 = scan_reminders(
        store,
        activity_client=activity,
        now=datetime(2028, 2, 1, 9, 0, tzinfo=UTC),
    )
    assert res_2028.emitted_tax == 1
    assert activity.stored[-1]["external_id"] == "tax:2027"
    assert activity.stored[-1]["extra"] == {
        "tax_year": 2027,
        "included_count": 1,
        "needs_review_count": 0,
        "unassigned_count": 1,
    }


def test_annual_tax_event_duplicate_activity_accept_and_watcher_e2e(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path / "data"))
    activity_store.initialize()
    store, _, _ = _make_ready_store(tmp_path, name="tax-e2e.db")
    _seed_doc(store, display_name=CANARY_DISPLAY, tax_year=2026)

    feb_now = datetime(2027, 2, 2, 12, 0, 0, tzinfo=UTC)
    with closing(TestClient(activity_app)) as act_client:
        asgi_activity = ASGIActivityClient(act_client)

        # Simulate crash between activity accept and local commit by pre-posting tax:2026.
        pre = documents_reminders.build_tax_packet_due_event(
            tax_year=2026,
            included_count=1,
            needs_review_count=0,
            unassigned_count=0,
            occurred_at="2027-02-02T12:00:00.000000Z",
        )
        r_pre = act_client.post("/activity/api/events", json=pre)
        assert r_pre.status_code == 200 and r_pre.json()["created"] is True

        # scan_reminders sees created=False duplicate and commits receipt cleanly.
        res = scan_reminders(store, activity_client=asgi_activity, now=feb_now)
        assert res.emitted_tax == 1
        assert res.duplicate_accepted == 1
        assert store.get_tax_reminder_receipt(2026) is not None

        # Next run posts nothing.
        calls_before = len(asgi_activity.calls)
        assert (
            scan_reminders(
                store, activity_client=asgi_activity, now=feb_now
            ).emitted_total
            == 0
        )
        assert len(asgi_activity.calls) == calls_before

        # Built-in `documents-reminders` watcher routes tax_packet_due into MainThread.
        watchers.initialize()
        automations.initialize()
        automations.install_builtins()
        act_events = act_client.get(
            "/activity/api/events", params={"source": "documents", "after": 0}
        ).json()["events"]
        assert len(act_events) == 1
        assert act_events[0]["kind"] == EVENT_KIND_TAX_PACKET_DUE

        class StaticActivity:
            def __init__(self, rows: list[dict[str, Any]]) -> None:
                self._rows = rows

            async def newest(self) -> int:
                return 0

            async def after(self, cursor: int, limit: int) -> list[dict[str, Any]]:
                return [r for r in self._rows if r["id"] > cursor][:limit]

        async def forbid_judge(*_args: Any):
            raise AssertionError("documents-reminders must never call judge")

        async def deliver_to_main() -> tuple[
            list[dict[str, Any]], list[dict[str, Any]]
        ]:
            thread = await MainThread.open()
            service = await MainThreadService.open(
                thread, tmp_path / "unused.sock", revision="test"
            )
            runner = watch_runner.Runner(
                StaticActivity(act_events),  # type: ignore[arg-type]
                watch_runner.host_events(service.enqueue_host_event),
                forbid_judge,  # type: ignore[arg-type]
            )
            await runner.poll()
            assert await runner.poll() == 1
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
            assert sent_texts == []
            return watchers.hits(), host_events

        hits, host_events = asyncio.run(deliver_to_main())
        assert len(hits) == 1
        assert hits[0]["outcome"] == "delivered"
        assert len(host_events) == 1
        assert CANARY_DISPLAY not in json.dumps(act_events)
        assert CANARY_DISPLAY not in json.dumps(host_events)


def test_tax_event_unready_fail_closed_startup_catch_up_and_pre_r6_upgrade(
    tmp_path: Path,
):
    # Unready vault fails closed on direct scan_tax_packet_due.
    unready = DocumentStore(
        key_adapter=InMemoryKeyAdapter.from_seed(b"unready-tax-seed"),
        db_path=tmp_path / "unready.db",
    )
    unready.initialize()
    with pytest.raises(VaultNotReadyError) as err:
        scan_tax_packet_due(
            unready,
            activity_client=FakeActivityClient(),
            now=datetime(2027, 2, 1, tzinfo=UTC),
        )
    assert err.value.code == "setup_required"

    # Startup catch-up retries activity outage for tax_packet_due and commits once.
    store, adapter, db_path = _make_ready_store(tmp_path, name="catchup-tax.db")
    _seed_doc(store, tax_year=2026)
    activity = FakeActivityClient()
    activity.fail_next.append(ActivityUnavailableError("activity_unreachable"))
    stop = asyncio.Event()
    result = asyncio.run(
        startup_catch_up(
            store,
            stop,
            activity_client=activity,
            attempts=3,
            retry_seconds=0.01,
            now=datetime(2027, 2, 5, 9, 0, tzinfo=UTC),
        )
    )
    assert result is not None and result.emitted_tax == 1
    assert store.get_tax_reminder_receipt(2026) is not None

    # Scheduled scan propagates corruption during tax scan.
    corrupt_store, _, corrupt_db = _make_ready_store(
        tmp_path, name="corrupt-tax-sched.db"
    )
    proc_doc = _seed_doc(corrupt_store, state="processing", tax_year=2026)
    with closing(sqlite3.connect(corrupt_db)) as conn, conn:
        raw = conn.execute(
            "SELECT metadata_ciphertext FROM documents WHERE id = ?", (proc_doc.id,)
        ).fetchone()[0]
        conn.execute(
            "UPDATE documents SET metadata_ciphertext = ? WHERE id = ?",
            (bytes([raw[0] ^ 0xFF]) + raw[1:], proc_doc.id),
        )
    with pytest.raises(VaultCorruptionError):
        run_scheduled_scan(
            store=corrupt_store,
            activity_client=FakeActivityClient(),
            now=datetime(2027, 2, 5, 9, 0, tzinfo=UTC),
        )

    # Pre-R6 DB upgrade (lacking tax_reminder_receipts) upgrades idempotently & cleanly.
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("DROP TABLE tax_reminder_receipts")
    upgraded = DocumentStore(key_adapter=adapter, db_path=db_path)
    upgraded.initialize()
    upgraded.initialize()
    assert inspect_db_state(db_path).corrupted is False
    assert upgraded.get_tax_reminder_receipt(2026) is None

    # Invalid receipt inputs fail closed.
    for bad_year, bad_ext, bad_ts in (
        (1969, "tax:1969", "2027-02-01T00:00:00.000000Z"),
        (2026, "tax:2025", "2027-02-01T00:00:00.000000Z"),
        (2026, "expiry:2026", "2027-02-01T00:00:00.000000Z"),
    ):
        with pytest.raises(ValueError):
            upgraded.record_tax_reminder_receipt(
                bad_year, event_external_id=bad_ext, emitted_at=bad_ts
            )


# ---------------------------------------------------------------------------
# 8. Static hygiene, redaction, zero writes on GET, zero plaintext leakage
# ---------------------------------------------------------------------------


def _imported_top_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    return imported


def _assert_canaries_absent(
    canaries: tuple[str, ...], text_blob: str, raw_blob: bytes
) -> None:
    for canary in canaries:
        assert canary not in text_blob
        assert canary.encode() not in raw_blob


def test_no_tempfiles_artifacts_agent_imports_or_packet_tables(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.DEBUG, logger="nm_core")
    pkg_dir = Path(documents_tax.__file__).resolve().parent
    forbidden = {"tempfile", "nm_svc_artifacts", "nm_svc_agent"}
    for filename in ("tax.py", "api.py", "reminders.py", "store.py"):
        imported = _imported_top_modules(pkg_dir / filename)
        assert imported.isdisjoint(forbidden), (filename, imported & forbidden)

    store, adapter, db_path = _make_ready_store(tmp_path)
    doc = _seed_doc(
        store,
        display_name=CANARY_DISPLAY,
        original_filename=CANARY_FILENAME,
        text=CANARY_OCR,
        source_ref=CANARY_SOURCE_REF,
        tax_year=2025,
    )

    # Redacted repr/str on every public tax model.
    summary = build_tax_year_summary(store, 2025)
    plan = plan_tax_export(store, 2025)
    redacted_reprs = "\n".join(
        f"{obj!r}\n{obj!s}"
        for obj in (summary, summary.included[0], plan, plan.entries[0])
    )
    _assert_canaries_absent(
        (CANARY_DISPLAY, CANARY_FILENAME, CANARY_OCR), redacted_reprs, b""
    )

    # Summary & export HTTP GETs write zero DB rows and create no packet table or files.
    app = create_app(key_adapter=adapter, db_path=db_path)
    with TestClient(app) as client, closing(sqlite3.connect(db_path)) as conn:
        tables_before = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert "tax_packets" not in tables_before
        assert not any("packet" in name for name in tables_before)
        data_ver_before = conn.execute("PRAGMA data_version").fetchone()[0]

        assert client.get(f"{TAX_URL}/2025").status_code == 200
        assert client.get(f"{TAX_URL}/2025/export").status_code == 200
        assert client.post(f"{TAX_URL}/2025").status_code == 405
        assert client.post(f"{TAX_URL}/2025/export").status_code == 405

        assert conn.execute("PRAGMA data_version").fetchone()[0] == data_ver_before
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone() == (1,)

    # Verify zero canary plaintext in logs or on disk (raw DB, WAL, logs).
    disk_bytes = b"\n".join(
        p.read_bytes()
        for p in {*tmp_path.rglob("*"), *log_dir().rglob("*")}
        if p.is_file()
    )
    _assert_canaries_absent(
        (
            CANARY_FILENAME,
            CANARY_DISPLAY,
            CANARY_OCR,
            CANARY_SOURCE_REF,
            KEY_SEED.decode(),
            KEY_SEED.hex(),
        ),
        caplog.text,
        disk_bytes,
    )

    # Verify weakref release of StreamingZipWriter after export completes.
    ref = weakref.ref(StreamingZipWriter())
    gc.collect()
    assert ref() is None
    assert doc.id.startswith("doc_")


class _PreemptedWorkerExecutor(ThreadPoolExecutor):
    """Executor whose workers stay unscheduled after they publish a result.

    A real pool worker keeps its finished work item, and with it the call's
    return value, until the OS runs that thread again. Under CI load that gap
    can outlast streaming a whole entry; this executor makes it every call.
    """

    def __init__(self) -> None:
        super().__init__(max_workers=1)
        self._release = threading.Event()
        self._threads: list[threading.Thread] = []

    def submit(self, fn, /, *args, **kwargs):  # type: ignore[override]
        future: Future[Any] = Future()

        def work() -> None:
            future.set_running_or_notify_cancel()
            try:
                result = fn(*args, **kwargs)
            except BaseException as exc:  # noqa: BLE001 - forwarded to the caller
                future.set_exception(exc)
                return
            future.set_result(result)
            self._release.wait(
                timeout=30
            )  # still holds `result`, like a preempted worker
            del result

        thread = threading.Thread(target=work, daemon=True)
        self._threads.append(thread)
        thread.start()
        return future

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        self._release.set()
        if wait:
            for thread in self._threads:
                thread.join(timeout=30)
        super().shutdown(wait=wait, cancel_futures=cancel_futures)


@pytest.mark.parametrize("preempted_workers", [False, True], ids=["pool", "preempted"])
def test_http_asgi_streaming_memory_upper_bound_and_start_disconnect(
    tmp_path: Path, preempted_workers: bool
):
    """Stream 6 x 4 MiB over full ASGI HTTP route without accumulating plaintext."""
    store, adapter, db_path = _make_ready_store(tmp_path, name="asgi-mem.db")
    doc_size = 4 * 1024 * 1024
    doc_count = 6
    for idx in range(doc_count):
        payload = (f"%PDF-1.7\nHTTP-{idx}\n".encode() + bytes([idx + 11]) * doc_size)[
            :doc_size
        ]
        _seed_doc(
            store,
            body=payload,
            tax_year=2025,
            created_at=f"2026-02-{idx + 1:02d}T00:00:00.000000Z",
        )
        del payload

    app = create_app(key_adapter=adapter, db_path=db_path)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "method": "GET",
        "path": f"{TAX_URL}/2025/export",
        "raw_path": f"{TAX_URL}/2025/export".encode(),
        "headers": [],
        "query_string": b"",
        "scheme": "http",
        "root_path": "",
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    total_bytes = 0
    max_chunk = 0
    started_status = 0

    async def send_discard(message: dict[str, Any]):
        nonlocal total_bytes, max_chunk, started_status
        if message["type"] == "http.response.start":
            started_status = message["status"]
        elif message["type"] == "http.response.body":
            body = message.get("body", b"")
            total_bytes += len(body)
            max_chunk = max(max_chunk, len(body))

    executor = _PreemptedWorkerExecutor()

    async def stream_export():
        if preempted_workers:
            asyncio.get_running_loop().set_default_executor(executor)
        await app(scope, receive, send_discard)

    with TestClient(app):
        gc.collect()
        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            asyncio.run(asyncio.wait_for(stream_export(), timeout=15))
            _cur, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
            executor.shutdown()

        assert started_status == 200
        assert total_bytes > doc_count * doc_size
        assert max_chunk <= 64 * 1024
        assert peak < 3 * doc_size, f"HTTP stream peak {peak} accumulated originals"

        # Disconnect on `http.response.start` (before any body chunk) still exits cleanly.
        async def send_fail_start(message: dict[str, Any]):
            if message["type"] == "http.response.start":
                raise OSError("disconnect before headers")

        asyncio.run(asyncio.wait_for(app(scope, receive, send_fail_start), timeout=5))


def test_open_original_for_version_validates_mime_version_and_size(tmp_path: Path):
    store, _, db_path = _make_ready_store(tmp_path, name="open-ver.db")
    doc = _seed_doc(store, body=PDF_BYTES, mime="application/pdf", tax_year=2025)
    assert (
        store.open_original_for_version(
            doc.id, expected_version=doc.version, expected_mime="application/pdf"
        )
        == PDF_BYTES
    )
    with pytest.raises(VersionConflictError):
        store.open_original_for_version(doc.id, expected_version=0)
    with pytest.raises(VaultCorruptionError):
        store.open_original_for_version(
            doc.id, expected_version=doc.version, expected_mime="image/png"
        )
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "UPDATE documents SET ciphertext_size = ciphertext_size + 1 WHERE id = ?",
            (doc.id,),
        )
    with pytest.raises(VaultCorruptionError):
        store.open_original_for_version(doc.id, expected_version=doc.version)


def test_real_scheduler_emits_annual_tax_event_once_on_feb_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import threading
    from datetime import timedelta

    data_dir = tmp_path / "sched-tax-data"
    monkeypatch.setenv("NM_DATA_DIR", str(data_dir))
    monkeypatch.setenv("NM_TZ", "UTC")
    db_path = data_dir / "documents" / "documents.db"
    adapter = InMemoryKeyAdapter.from_seed(b"sched-tax-seed")
    store = DocumentStore(key_adapter=adapter, db_path=db_path)
    store.initialize()
    store.acknowledge_recovery()
    _seed_doc(store, tax_year=2026)

    activity = FakeActivityClient()
    monkeypatch.setattr(documents_store_module, "default_key_adapter", lambda: adapter)
    monkeypatch.setattr(
        documents_reminders, "default_activity_client", lambda: activity
    )

    manifest = load_manifest(Path(__file__).resolve().parents[1] / "service.toml")
    # Drive two hourly reminders-scan ticks (01:00 and 02:00 UTC) on 2027-02-01.
    # Patch datetime.now inside reminders to deterministic 2027-02-01 clock.
    feb_clock = datetime(2027, 2, 1, 0, 59, 0, tzinfo=UTC)
    end = datetime(2027, 2, 1, 2, 5, 0, tzinfo=UTC)
    stop = threading.Event()

    def advance(seconds: float) -> bool:
        nonlocal feb_clock
        feb_clock += timedelta(seconds=seconds)
        if feb_clock > end:
            stop.set()
            return True
        return False

    real_format = documents_reminders._format_utc_timestamp

    def frozen_format(value: datetime | None) -> tuple[datetime, str]:
        return real_format(feb_clock if value is None else value)

    monkeypatch.setattr(documents_reminders, "_format_utc_timestamp", frozen_format)
    monkeypatch.setattr(stop, "wait", advance)
    run_scheduler(manifest, stop, clock=lambda: feb_clock)

    receipts = Runs(manifest).recent()
    rem_runs = [r for r in receipts if r.schedule == "reminders-scan"]
    assert len(rem_runs) == 2
    assert all(r.status == "succeeded" for r in rem_runs)
    # Exactly one tax:2026 event emitted across both hourly ticks!
    assert len(activity.stored) == 1
    assert activity.stored[0]["external_id"] == "tax:2026"
    assert len(activity.calls) == 1
    assert store.get_tax_reminder_receipt(2026) is not None


def test_tax_summary_bucket_paging_reaches_candidate_only_and_review_rows(
    tmp_path: Path,
):
    store, adapter, db_path = _make_ready_store(tmp_path, name="paged.db")
    inc_ids = [
        _seed_doc(
            store,
            display_name=f"Confirmed {i}",
            tax_year=2025,
            created_at=f"2026-02-0{i + 1}T10:00:00.000000Z",
        ).id
        for i in range(3)
    ]
    rev_ids = [
        _seed_doc(
            store,
            display_name="Processing 2025",
            state="processing",
            review_state="none",
            needs_review=False,
            tax_year=2025,
            created_at="2026-02-10T10:00:00.000000Z",
        ).id,
        _seed_doc(
            store,
            display_name="Unconfirmed Year 2025",
            state="ready",
            review_state="reviewed",
            needs_review=False,
            tax_year=2025,
            tax_year_confirmed=False,
            created_at="2026-02-11T10:00:00.000000Z",
        ).id,
        _seed_doc(
            store,
            display_name="Wrong Category 2025",
            state="ready",
            review_state="reviewed",
            needs_review=False,
            category="other",
            tax_year=2025,
            created_at="2026-02-12T10:00:00.000000Z",
        ).id,
    ]
    un_ids = [
        _seed_doc(
            store,
            display_name="Unassigned Tax Receipt",
            category="tax_receipt",
            tax_year=None,
            tax_year_confirmed=False,
            created_at="2026-02-20T10:00:00.000000Z",
        ).id,
        _seed_doc(
            store,
            display_name="Candidate Only Uncategorized",
            category=None,
            category_confirmed=False,
            tax_year=None,
            tax_year_confirmed=False,
            candidates=[{"category": "tax_receipt", "score": 3}],
            created_at="2026-02-21T10:00:00.000000Z",
        ).id,
        _seed_doc(
            store,
            display_name="Candidate Only Other",
            category="other",
            category_confirmed=False,
            tax_year=None,
            tax_year_confirmed=False,
            candidates=[{"category": "tax_receipt", "score": 2}],
            created_at="2026-02-22T10:00:00.000000Z",
        ).id,
    ]

    app = create_app(key_adapter=adapter, db_path=db_path)
    with TestClient(app) as client:
        page1 = client.get(f"{TAX_URL}/2025?limit=2")
        assert page1.status_code == 200
        assert page1.headers["cache-control"] == "no-store"
        b1 = page1.json()
        assert b1["counts"] == {"included": 3, "needs_review": 3, "unassigned": 3}
        assert [r["id"] for r in b1["unassigned"]] == un_ids[:2]
        assert b1["truncated"] == {
            "included": True,
            "needs_review": True,
            "unassigned": True,
            "scan": False,
        }

        # Page 2 of unassigned reaches candidate-only row (`category="other"`).
        un_p2 = client.get(f"{TAX_URL}/2025?bucket=unassigned&offset=2&limit=2")
        assert un_p2.status_code == 200
        assert un_p2.headers["cache-control"] == "no-store"
        un_body = un_p2.json()
        assert un_body["counts"] == {"included": 3, "needs_review": 3, "unassigned": 3}
        assert un_body["included"] == []
        assert un_body["needs_review"] == []
        assert [r["id"] for r in un_body["unassigned"]] == [un_ids[2]]
        assert un_body["unassigned"][0]["category"] == "other"
        assert un_body["truncated"]["unassigned"] is False
        assert CANARY_FILENAME not in un_p2.text
        assert CANARY_OCR not in un_p2.text

        # Page 2 of needs_review reaches non-flag review row (`category="other"`, `needs_review=False`).
        rev_p2 = client.get(f"{TAX_URL}/2025?bucket=needs_review&offset=2&limit=2")
        assert rev_p2.status_code == 200
        rev_body = rev_p2.json()
        assert [r["id"] for r in rev_body["needs_review"]] == [rev_ids[2]]
        assert rev_body["truncated"]["needs_review"] is False

        # Middle/final/past-end offsets for included.
        inc_mid = client.get(f"{TAX_URL}/2025?bucket=included&offset=1&limit=1").json()
        assert [r["id"] for r in inc_mid["included"]] == [inc_ids[1]]
        assert inc_mid["truncated"]["included"] is True
        inc_tail = client.get(f"{TAX_URL}/2025?bucket=included&offset=2&limit=5").json()
        assert [r["id"] for r in inc_tail["included"]] == [inc_ids[2]]
        assert inc_tail["truncated"]["included"] is False
        inc_past = client.get(
            f"{TAX_URL}/2025?bucket=included&offset=10&limit=5"
        ).json()
        assert inc_past["included"] == []
        assert inc_past["truncated"]["included"] is False

        # Strict 422 validation on bucket/offset query params.
        for bad_query, code in [
            ("offset=1", "invalid_query"),
            ("offset=0", "invalid_query"),
            ("bucket=bogus", "invalid_filter"),
            ("bucket=unassigned&offset=-1", "invalid_pagination"),
            ("bucket=unassigned&offset=abc", "invalid_pagination"),
            ("bucket=unassigned&offset=100001", "invalid_pagination"),
            ("bucket=included&bucket=unassigned", "invalid_query"),
            ("bucket=included&offset=0&offset=1", "invalid_query"),
        ]:
            resp = client.get(f"{TAX_URL}/2025?{bad_query}")
            _assert_error(resp, 422, code)

    with pytest.raises(DomainValidationError) as err_off:
        build_tax_year_summary(store, 2025, offset=1)
    assert err_off.value.code == "invalid_pagination"
