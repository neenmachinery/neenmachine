"""Focused workflow, concurrency, crash-recovery, CAS, rollback, and privacy tests (NM-268 S2c).

Uses in-memory fake keys, fake OCR/classifier seams, synthetic bytes, and isolated
scratch SQLite databases only. Never touches macOS Keychain, live data, or network.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import traceback
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path

import pytest
from nm_core.config import data_dir
from nm_core.errors import SafeError
from nm_svc_documents import (
    MAX_JOB_ATTEMPTS,
    OCR_ERROR_CODES,
    PROCESSING_ERROR_CODES,
    RECOVERY_ERROR_CODE,
    RETRYABLE_OCR_ERROR_CODES,
    TERMINAL_OCR_ERROR_CODES,
    WORKER_ERROR_CODES,
    DocumentProcessor,
    DocumentStore,
    FakeOCRBackend,
    InMemoryKeyAdapter,
    InvalidIntakeError,
    JobConflictError,
    OCRError,
    OCRResult,
    PageOCR,
    ProcessingError,
    ProcessingOutcome,
    VaultCorruptionError,
    VaultError,
    VaultNotReadyError,
    VersionConflictError,
    is_retryable_error_code,
)
from nm_svc_documents.rules import (
    ClassificationResult,
    OCRPageProtocol,
    RulesInputError,
    classify_pages,
)

CANARY_ORIGINAL = b"%PDF-1.4\n% SYNTHETIC-S2C-ORIGINAL-CANARY-4481-DO-NOT-LEAK\n%%EOF\n"
CANARY_FILENAME = "canary_s2c_passport_scan_2031.pdf"
CANARY_DISPLAY = "Canary-S2C-Passport-Display-2031"
CANARY_SOURCE_REF = "imsg-s2c-canary-ref-9918"
CANARY_PASSPORT_TOKEN = "CANARYPASSPORTTOKEN7721"
CANARY_REVIEW_TOKEN = "CANARYREVIEWTOKEN8832"
CANARY_CLASSIFIER_SECRET = "CANARYCLASSIFIERSECRET9943"

PASSPORT_OCR_TEXT = (
    "CANADA\n"
    "PASSPORT / PASSEPORT\n"
    f"Surname / Nom: {CANARY_PASSPORT_TOKEN}\n"
    "Nationality / Nationalité: CANADIAN\n"
    "Date of issue / Date de délivrance\n"
    "14 MAY / MAI 2021\n"
    "Date of expiry / Date d'expiration\n"
    "14 MAY / MAI 2031\n"
)

NEEDS_REVIEW_OCR_TEXT = (
    "CANADA\n"
    "PASSPORT\n"
    f"Holder: {CANARY_REVIEW_TOKEN}\n"
    "Nationality: CANADIAN\n"
    "Date of expiry: 03/07/2031\n"
)

BASE_CANARIES: tuple[bytes, ...] = (
    b"SYNTHETIC-S2C-ORIGINAL-CANARY-4481",
    CANARY_FILENAME.encode("utf-8"),
    CANARY_DISPLAY.encode("utf-8"),
    CANARY_SOURCE_REF.encode("utf-8"),
    CANARY_PASSPORT_TOKEN.encode("utf-8"),
    CANARY_REVIEW_TOKEN.encode("utf-8"),
    CANARY_CLASSIFIER_SECRET.encode("utf-8"),
    b"2031-05-14",
    b"2021-05-14",
    b"2031-07-03",
    b"passport",
    b"category_anchor_match",
)


def _make_ready_store(
    seed: bytes = b"s2c-deterministic-key",
    *,
    db_path: Path | None = None,
) -> tuple[DocumentStore, InMemoryKeyAdapter]:
    adapter = InMemoryKeyAdapter.from_seed(seed)
    store = DocumentStore(key_adapter=adapter, db_path=db_path)
    store.initialize()
    store.acknowledge_recovery()
    return store, adapter


def _checkpoint_and_read_all_db_bytes(db_path: Path) -> bytes:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    buf = bytearray()
    for sibling in sorted(db_path.parent.iterdir()):
        if sibling.is_file():
            buf.extend(sibling.read_bytes())
    return bytes(buf)


def _assert_no_canaries(raw: bytes, extra: tuple[bytes, ...] = ()) -> None:
    lowered = raw.lower()
    for needle in (*BASE_CANARIES, *extra):
        assert needle not in raw, f"leaked canary: {needle!r}"
        assert needle.lower() not in lowered, f"leaked case-folded canary: {needle!r}"


def _assert_logs_and_obj_clean(
    caplog: pytest.LogCaptureFixture,
    objs: Sequence[object] = (),
    extra: tuple[bytes, ...] = (),
) -> None:
    combined = "\n".join(rec.getMessage() for rec in caplog.records).encode()
    _assert_no_canaries(combined, extra=extra)
    for obj in objs:
        rendered = f"{obj!r}\n{obj!s}".encode()
        _assert_no_canaries(rendered, extra=extra)


class CallableOCRBackend:
    """Test double implementing `OCRBackend` via an injected callback."""

    def __init__(self, fn: Callable[[bytes, str], OCRResult]) -> None:
        self._fn = fn
        self.calls = 0

    def recognize(
        self,
        data: bytes,
        mime: str,
        *,
        max_bytes: int = 25 * 1024 * 1024,
        max_pages: int = 100,
        timeout_seconds: float = 300.0,
    ) -> OCRResult:
        self.calls += 1
        return self._fn(data, mime)


def _ocr_result(
    text: str,
    *,
    mime: str = "application/pdf",
    confidence: float = 0.97,
    truncated: bool = False,
) -> OCRResult:
    return OCRResult(
        mime=mime,
        page_count=1,
        pages=(PageOCR(1, "fake", text, confidence, 4.5),),
        text=text,
        truncated=truncated,
        elapsed_ms=5.2,
        peak_rss_mb=42.0,
        backend="fake",
    )


def _install_abort_trigger(
    db_path: Path, *, name: str, table: str, message: str
) -> None:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            f"""
            CREATE TRIGGER {name}
            BEFORE UPDATE ON {table}
            BEGIN
                SELECT RAISE(ABORT, '{message}');
            END
            """
        )
        conn.commit()


def _drop_trigger(db_path: Path, name: str) -> None:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        conn.commit()


# ---------------------------------------------------------------------------
# 1. Error taxonomy invariants & fixed 3-attempt policy (no caller overrides)
# ---------------------------------------------------------------------------


def test_error_code_partition_and_content_free_processing_error():
    assert TERMINAL_OCR_ERROR_CODES & RETRYABLE_OCR_ERROR_CODES == frozenset()
    assert TERMINAL_OCR_ERROR_CODES | RETRYABLE_OCR_ERROR_CODES == OCR_ERROR_CODES
    assert PROCESSING_ERROR_CODES == OCR_ERROR_CODES | WORKER_ERROR_CODES
    assert MAX_JOB_ATTEMPTS == 3
    assert RECOVERY_ERROR_CODE == "worker_interrupted"

    for code in TERMINAL_OCR_ERROR_CODES:
        assert is_retryable_error_code(code) is False
    for code in RETRYABLE_OCR_ERROR_CODES | WORKER_ERROR_CODES:
        assert is_retryable_error_code(code) is True
    assert is_retryable_error_code("not_a_real_code") is False

    err = ProcessingError("processing_failed")
    assert isinstance(err, SafeError)
    assert isinstance(err, VaultError)
    assert str(err) == "processing_failed"
    assert repr(err) == "ProcessingError('processing_failed')"
    assert err.__cause__ is None
    assert err.__context__ is None

    canary = "PRIVATE-ERROR-CODE-CANARY-3319"
    with pytest.raises(ValueError) as bad_err:
        ProcessingError(canary)
    assert canary not in str(bad_err.value)
    assert canary not in repr(bad_err.value)


# ---------------------------------------------------------------------------
# 2. Success path (ready + none), FIFO order, confirmed-field preservation
# ---------------------------------------------------------------------------


def test_processor_success_publishes_encrypted_text_metadata_and_ready_state(
    tmp_path, monkeypatch, caplog
):
    isolated_tmp = tmp_path / "tmpdir-success"
    isolated_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(isolated_tmp))
    caplog.set_level(logging.DEBUG)

    store, _ = _make_ready_store(b"s2c-success-seed")
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="imessage",
        source_ref=CANARY_SOURCE_REF,
        metadata={
            "display_name": CANARY_DISPLAY,
            "original_filename": CANARY_FILENAME,
        },
    )

    ocr = FakeOCRBackend({"application/pdf": PASSPORT_OCR_TEXT})
    processor = DocumentProcessor(store, ocr_backend=ocr)

    outcome = processor.run_one()
    assert outcome == ProcessingOutcome(
        document_id=receipt.id,
        document_state="ready",
        review_state="none",
        document_version=2,
        job_state="done",
        attempts=1,
        error_code=None,
    )
    assert processor.run_one() is None

    summary = store.get_summary(receipt.id)
    assert summary is not None
    assert summary.state == "ready"
    assert summary.review_state == "none"
    assert summary.version == 2
    assert summary.last_error_code is None

    job = store.get_job(receipt.id)
    assert job is not None
    assert job.state == "done"
    assert job.attempts == 1
    assert job.started_at is None

    opened = store.open_document(receipt.id)
    assert opened.original == CANARY_ORIGINAL
    assert opened.text == PASSPORT_OCR_TEXT
    meta = opened.metadata
    assert meta["display_name"] == CANARY_DISPLAY
    assert meta["original_filename"] == CANARY_FILENAME
    assert meta["category"] == "passport"
    assert meta["issue_date"] == "2021-05-14"
    assert meta["expiry_date"] == "2031-05-14"
    assert meta["tax_year"] is None
    assert meta["needs_review"] is False
    assert meta["confirmations"] == {
        "category": True,
        "issue_date": True,
        "expiry_date": True,
        "tax_year": False,
    }
    assert "category_anchor_match" in meta["reasons"]
    assert "expiry_label_match" in meta["reasons"]
    assert meta["proposals"]["category"] == "passport"
    assert meta["proposals"]["expiry_date"] == "2031-05-14"
    assert meta["ocr"]["backend"] == "fake"
    assert meta["ocr"]["page_count"] == 1
    assert meta["ocr"]["truncated"] is False
    assert len(meta["ocr"]["pages"]) == 1
    assert "text" not in meta["ocr"]["pages"][0]
    assert meta["ocr"]["pages"][0]["char_count"] == len(PASSPORT_OCR_TEXT)

    # Zero temp files and zero plaintext leaks in DB, logs, or outcome repr.
    assert list(isolated_tmp.iterdir()) == []
    db_path = data_dir() / "documents" / "documents.db"
    _assert_no_canaries(_checkpoint_and_read_all_db_bytes(db_path))
    _assert_logs_and_obj_clean(caplog, objs=(outcome, summary, job))


def test_processor_claims_oldest_pending_first_and_preserves_confirmed_fields():
    store, _ = _make_ready_store(b"s2c-fifo-seed")
    first = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={
            "display_name": "First",
            "category": "lease",
            "expiry_date": "2035-01-01",
            "confirmations": {"category": True, "expiry_date": True},
        },
    )
    second = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "Second"},
    )

    processor = DocumentProcessor(
        store, ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_OCR_TEXT})
    )
    out1 = processor.run_one()
    out2 = processor.run_one()
    assert out1 is not None and out1.document_id == first.id
    assert out2 is not None and out2.document_id == second.id
    assert processor.run_one() is None

    first_meta = store.open_metadata(first.id)
    # Operator-confirmed category & expiry_date survive while proposals keep rules output.
    assert first_meta["category"] == "lease"
    assert first_meta["expiry_date"] == "2035-01-01"
    assert first_meta["confirmations"]["category"] is True
    assert first_meta["confirmations"]["expiry_date"] is True
    assert first_meta["proposals"]["category"] == "passport"
    assert first_meta["proposals"]["expiry_date"] == "2031-05-14"


# ---------------------------------------------------------------------------
# 3. Rules needs_review -> document needs_review + review_state pending
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case", "ocr_res", "expected_reason"),
    [
        (
            "ambiguous_date",
            _ocr_result(NEEDS_REVIEW_OCR_TEXT, confidence=0.96),
            "ambiguous_date",
        ),
        (
            "low_ocr_confidence",
            _ocr_result(PASSPORT_OCR_TEXT, confidence=0.58),
            "low_ocr_confidence",
        ),
        (
            "truncated_ocr_output",
            _ocr_result(PASSPORT_OCR_TEXT, confidence=0.98, truncated=True),
            "input_truncated",
        ),
    ],
)
def test_processor_needs_review_yields_needs_review_and_pending(
    case: str,
    ocr_res: OCRResult,
    expected_reason: str,
    caplog,
):
    caplog.set_level(logging.DEBUG)
    store, _ = _make_ready_store(f"s2c-review-{case}".encode())
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"original_filename": CANARY_FILENAME},
    )

    processor = DocumentProcessor(
        store, ocr_backend=CallableOCRBackend(lambda _data, _mime: ocr_res)
    )
    outcome = processor.run_one()
    assert outcome == ProcessingOutcome(
        document_id=receipt.id,
        document_state="needs_review",
        review_state="pending",
        document_version=2,
        job_state="done",
        attempts=1,
        error_code=None,
    )

    opened = store.open_document(receipt.id)
    assert opened.summary.state == "needs_review"
    assert opened.summary.review_state == "pending"
    assert opened.metadata["needs_review"] is True
    assert expected_reason in opened.metadata["reasons"]
    assert expected_reason in opened.metadata["proposals"]["reasons"]
    if case == "truncated_ocr_output":
        assert opened.metadata["ocr"]["truncated"] is True
        assert opened.metadata["confirmations"] == {
            "category": False,
            "issue_date": False,
            "expiry_date": False,
            "tax_year": False,
        }

    db_path = data_dir() / "documents" / "documents.db"
    _assert_no_canaries(_checkpoint_and_read_all_db_bytes(db_path))
    _assert_logs_and_obj_clean(caplog, objs=(outcome, opened.summary))


# ---------------------------------------------------------------------------
# 4. Terminal OCR failures fail immediately on attempt 1 without retry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("error_code", sorted(TERMINAL_OCR_ERROR_CODES))
def test_terminal_ocr_failure_does_not_retry_and_keeps_encrypted_original(
    error_code: str, caplog
):
    caplog.set_level(logging.DEBUG)
    store, _ = _make_ready_store(f"s2c-term-{error_code}".encode())
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"original_filename": CANARY_FILENAME},
    )

    def _raise_terminal(_data: bytes, _mime: str) -> OCRResult:
        raise OCRError(error_code)

    ocr = CallableOCRBackend(_raise_terminal)
    processor = DocumentProcessor(store, ocr_backend=ocr)

    outcome = processor.run_one()
    assert outcome == ProcessingOutcome(
        document_id=receipt.id,
        document_state="failed",
        review_state="pending",
        document_version=1,
        job_state="failed",
        attempts=1,
        error_code=error_code,
    )
    # Must never retry terminal OCR errors.
    assert processor.run_one() is None
    assert ocr.calls == 1

    summary = store.get_summary(receipt.id)
    job = store.get_job(receipt.id)
    assert summary is not None and summary.state == "failed"
    assert summary.review_state == "pending"
    assert summary.last_error_code == error_code
    assert job is not None and job.state == "failed"
    assert job.attempts == 1
    assert job.started_at is None
    assert store.open_original(receipt.id) == CANARY_ORIGINAL
    assert store.open_text(receipt.id) is None

    db_path = data_dir() / "documents" / "documents.db"
    _assert_no_canaries(_checkpoint_and_read_all_db_bytes(db_path))
    _assert_logs_and_obj_clean(caplog, objs=(outcome, summary, job))


# ---------------------------------------------------------------------------
# 5. Retryable OCR failures retry through max 3 attempts (or recover on retry)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("error_code", sorted(RETRYABLE_OCR_ERROR_CODES))
def test_retryable_ocr_failure_retries_through_max_attempts(error_code: str, caplog):
    caplog.set_level(logging.DEBUG)
    store, _ = _make_ready_store(f"s2c-retry-{error_code}".encode())
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"original_filename": CANARY_FILENAME},
    )

    def _raise_retryable(_data: bytes, _mime: str) -> OCRResult:
        raise OCRError(error_code)

    ocr = CallableOCRBackend(_raise_retryable)
    processor = DocumentProcessor(store, ocr_backend=ocr)

    for attempt in (1, 2):
        out = processor.run_one()
        assert out == ProcessingOutcome(
            document_id=receipt.id,
            document_state="processing",
            review_state="none",
            document_version=1,
            job_state="pending",
            attempts=attempt,
            error_code=error_code,
        )
        job = store.get_job(receipt.id)
        assert job is not None and job.state == "pending" and job.attempts == attempt
        assert job.started_at is None

    final = processor.run_one()
    assert final == ProcessingOutcome(
        document_id=receipt.id,
        document_state="failed",
        review_state="pending",
        document_version=1,
        job_state="failed",
        attempts=MAX_JOB_ATTEMPTS,
        error_code=error_code,
    )
    assert processor.run_one() is None
    assert ocr.calls == MAX_JOB_ATTEMPTS
    assert store.open_original(receipt.id) == CANARY_ORIGINAL
    _assert_logs_and_obj_clean(caplog, objs=(final,))


def test_retryable_ocr_failure_succeeds_on_later_attempt_and_clears_error_code():
    store, _ = _make_ready_store(b"s2c-transient-recover")
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": CANARY_DISPLAY},
    )

    attempts = {"n": 0}

    def _flaky(_data: bytes, _mime: str) -> OCRResult:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise OCRError("ocr_timeout")
        return _ocr_result(PASSPORT_OCR_TEXT)

    processor = DocumentProcessor(store, ocr_backend=CallableOCRBackend(_flaky))
    first = processor.run_one()
    assert first is not None
    assert first.job_state == "pending"
    assert first.document_state == "processing"
    assert first.error_code == "ocr_timeout"
    assert first.attempts == 1

    second = processor.run_one()
    assert second == ProcessingOutcome(
        document_id=receipt.id,
        document_state="ready",
        review_state="none",
        document_version=2,
        job_state="done",
        attempts=2,
        error_code=None,
    )
    summary = store.get_summary(receipt.id)
    assert summary is not None and summary.last_error_code is None


# ---------------------------------------------------------------------------
# 6. Unexpected classifier/OCR exceptions -> fixed processing_failed, no leaks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "failure_mode",
    [
        "classifier_runtime_error",
        "classifier_rules_input_error",
        "classifier_bad_return_type",
        "ocr_unexpected_value_error",
        "ocr_surrogate_text",
    ],
)
def test_unexpected_processing_failures_map_to_processing_failed_without_canary_leak(
    failure_mode: str, caplog
):
    caplog.set_level(logging.DEBUG)
    store, _ = _make_ready_store(f"s2c-unexp-{failure_mode}".encode())
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"original_filename": CANARY_FILENAME},
    )

    def _ocr_fn(_data: bytes, _mime: str) -> OCRResult:
        if failure_mode == "ocr_unexpected_value_error":
            raise ValueError(f"ocr boom {CANARY_CLASSIFIER_SECRET} {CANARY_FILENAME}")
        if failure_mode == "ocr_surrogate_text":
            return _ocr_result(f"{CANARY_CLASSIFIER_SECRET}\ud800")
        return _ocr_result(PASSPORT_OCR_TEXT)

    def _classifier(
        pages: Sequence[OCRPageProtocol], *, locale: str = "en-CA"
    ) -> ClassificationResult:
        if failure_mode == "classifier_runtime_error":
            raise RuntimeError(
                f"classifier leak {CANARY_CLASSIFIER_SECRET} {CANARY_PASSPORT_TOKEN}"
            )
        if failure_mode == "classifier_rules_input_error":
            raise RulesInputError("invalid_pages")
        if failure_mode == "classifier_bad_return_type":
            return {"leaked": CANARY_CLASSIFIER_SECRET}  # type: ignore[return-value]
        return classify_pages(pages, locale=locale)

    processor = DocumentProcessor(
        store,
        ocr_backend=CallableOCRBackend(_ocr_fn),
        classifier=_classifier,
    )

    for attempt in (1, 2):
        out = processor.run_one()
        assert out == ProcessingOutcome(
            document_id=receipt.id,
            document_state="processing",
            review_state="none",
            document_version=1,
            job_state="pending",
            attempts=attempt,
            error_code="processing_failed",
        )
        _assert_logs_and_obj_clean(caplog, objs=(out,))

    final = processor.run_one()
    assert final == ProcessingOutcome(
        document_id=receipt.id,
        document_state="failed",
        review_state="pending",
        document_version=1,
        job_state="failed",
        attempts=MAX_JOB_ATTEMPTS,
        error_code="processing_failed",
    )
    assert processor.run_one() is None

    db_path = data_dir() / "documents" / "documents.db"
    _assert_no_canaries(_checkpoint_and_read_all_db_bytes(db_path))
    _assert_logs_and_obj_clean(
        caplog,
        objs=(final, store.get_summary(receipt.id), store.get_job(receipt.id)),
    )


def test_unexpected_classifier_error_suppresses_context_when_finish_raises(caplog):
    caplog.set_level(logging.DEBUG)
    store, _ = _make_ready_store(b"s2c-suppress-context")
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"original_filename": CANARY_FILENAME},
    )
    db_path = data_dir() / "documents" / "documents.db"
    called = False

    def _crashing_classifier(
        _pages: Sequence[OCRPageProtocol], *, locale: str = "en-CA"
    ) -> ClassificationResult:
        nonlocal called
        called = True
        _install_abort_trigger(
            db_path,
            name="fail_job_update_after_crash",
            table="document_jobs",
            message="synthetic fail_job abort",
        )
        raise RuntimeError(
            f"SECRET-CONTEXT-LEAK {CANARY_CLASSIFIER_SECRET} {CANARY_PASSPORT_TOKEN}"
        )

    processor = DocumentProcessor(
        store,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_OCR_TEXT}),
        classifier=_crashing_classifier,
    )
    with pytest.raises(sqlite3.IntegrityError, match="synthetic fail_job abort") as exc:
        processor.run_one()

    assert called is True
    # Caught classifier exception MUST NOT survive as __context__ or __cause__.
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    formatted = "".join(traceback.format_exception(exc.value)).encode()
    _assert_no_canaries(formatted, extra=(b"SECRET-CONTEXT-LEAK",))
    _assert_logs_and_obj_clean(caplog, extra=(b"SECRET-CONTEXT-LEAK",))

    # Rolled back cleanly: neither documents nor document_jobs was partially updated.
    _drop_trigger(db_path, "fail_job_update_after_crash")
    summary = store.get_summary(receipt.id)
    job = store.get_job(receipt.id)
    assert summary is not None
    assert summary.version == 1
    assert summary.state == "processing"
    assert summary.last_error_code is None
    assert job is not None
    assert job.state == "running"
    assert job.attempts == 1


# ---------------------------------------------------------------------------
# 7. Process death after claim -> restart recovery & recovery at max attempts
# ---------------------------------------------------------------------------


def _spawn_crash_after_claim(db_path: Path, key_seed_hex: str) -> int:
    script = """
import os
from pathlib import Path
from nm_svc_documents import DocumentProcessor, DocumentStore, InMemoryKeyAdapter

db_path = Path(os.environ["TEST_DB_PATH"])
seed = bytes.fromhex(os.environ["TEST_KEY_SEED_HEX"])
store = DocumentStore(key_adapter=InMemoryKeyAdapter.from_seed(seed), db_path=db_path)
store.initialize()

class CrashingOCR:
    def recognize(self, data, mime, **kwargs):
        os._exit(137)

processor = DocumentProcessor(store, ocr_backend=CrashingOCR())
processor.run_one()
"""
    env = {
        **os.environ,
        "TEST_DB_PATH": str(db_path),
        "TEST_KEY_SEED_HEX": key_seed_hex,
    }
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return proc.returncode


def test_process_death_after_claim_leaves_running_and_restart_recovery_repairs(caplog):
    caplog.set_level(logging.DEBUG)
    seed = b"s2c-process-death-seed"
    store, adapter = _make_ready_store(seed)
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"original_filename": CANARY_FILENAME},
    )
    db_path = data_dir() / "documents" / "documents.db"

    rc = _spawn_crash_after_claim(db_path, seed.hex())
    assert rc == 137

    # Fresh store & processor after crash: job is orphaned in `running`.
    restarted_store = DocumentStore(key_adapter=adapter, db_path=db_path)
    restarted_store.initialize()
    job_before = restarted_store.get_job(receipt.id)
    doc_before = restarted_store.get_summary(receipt.id)
    assert job_before is not None and job_before.state == "running"
    assert job_before.attempts == 1
    assert job_before.started_at is not None
    assert doc_before is not None and doc_before.state == "processing"
    assert doc_before.last_error_code is None

    restarted_processor = DocumentProcessor(
        restarted_store,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_OCR_TEXT}),
    )
    # No parallel claim while an orphaned job is still running.
    assert restarted_processor.run_one() is None

    # Recovery works even if master key is temporarily unavailable at startup.
    locked_store = DocumentStore(
        key_adapter=InMemoryKeyAdapter.unavailable("keychain_locked"),
        db_path=db_path,
    )
    locked_store.initialize()
    recovered = locked_store.recover_running_jobs()
    assert len(recovered) == 1
    assert recovered[0].document_id == receipt.id
    assert recovered[0].job_state == "pending"
    assert recovered[0].document_state == "processing"
    assert recovered[0].review_state == "none"
    assert recovered[0].attempts == 1
    assert recovered[0].error_code == RECOVERY_ERROR_CODE

    # Idempotent second recovery does nothing.
    assert restarted_processor.recover_on_startup() == ()

    # Now unlocked processor claims attempt 2 and finishes cleanly.
    outcome = restarted_processor.run_one()
    assert outcome == ProcessingOutcome(
        document_id=receipt.id,
        document_state="ready",
        review_state="none",
        document_version=2,
        job_state="done",
        attempts=2,
        error_code=None,
    )
    _assert_logs_and_obj_clean(caplog, objs=(recovered[0], outcome))


def test_restart_recovery_at_max_attempts_marks_job_and_document_terminal_failed(
    caplog,
):
    caplog.set_level(logging.DEBUG)
    seed = b"s2c-recovery-max-seed"
    store, adapter = _make_ready_store(seed)
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"original_filename": CANARY_FILENAME},
    )
    db_path = data_dir() / "documents" / "documents.db"

    # Crash and recover on attempts 1 and 2 -> both requeue to pending.
    for attempt in (1, 2):
        assert _spawn_crash_after_claim(db_path, seed.hex()) == 137
        recovered = store.recover_running_jobs()
        assert len(recovered) == 1
        assert recovered[0].job_state == "pending"
        assert recovered[0].document_state == "processing"
        assert recovered[0].attempts == attempt
        assert recovered[0].error_code == RECOVERY_ERROR_CODE

    # Crash on attempt 3 (max attempts) -> recovery transitions to terminal failed.
    assert _spawn_crash_after_claim(db_path, seed.hex()) == 137
    restarted_store = DocumentStore(key_adapter=adapter, db_path=db_path)
    restarted_store.initialize()
    processor = DocumentProcessor(
        restarted_store,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_OCR_TEXT}),
    )

    final_recovered = processor.recover_on_startup()
    assert len(final_recovered) == 1
    assert final_recovered[0].document_id == receipt.id
    assert final_recovered[0].job_state == "failed"
    assert final_recovered[0].document_state == "failed"
    assert final_recovered[0].review_state == "pending"
    assert final_recovered[0].attempts == MAX_JOB_ATTEMPTS
    assert final_recovered[0].error_code == RECOVERY_ERROR_CODE

    assert processor.recover_on_startup() == ()
    assert processor.run_one() is None

    summary = restarted_store.get_summary(receipt.id)
    job = restarted_store.get_job(receipt.id)
    assert summary is not None
    assert summary.state == "failed"
    assert summary.review_state == "pending"
    assert summary.version == 1
    assert summary.last_error_code == RECOVERY_ERROR_CODE
    assert job is not None
    assert job.state == "failed"
    assert job.attempts == MAX_JOB_ATTEMPTS
    assert job.started_at is None
    assert restarted_store.open_original(receipt.id) == CANARY_ORIGINAL
    _assert_logs_and_obj_clean(caplog, objs=(final_recovered[0], summary, job))


# ---------------------------------------------------------------------------
# 8. Concurrent duplicate claim returns one owner; no parallel jobs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pending_count", [1, 2])
def test_concurrent_duplicate_claim_returns_exactly_one_owner(pending_count: int):
    seed = f"s2c-conc-{pending_count}".encode()
    store, _ = _make_ready_store(seed)
    receipts = [
        store.ingest(
            CANARY_ORIGINAL,
            mime="application/pdf",
            source_kind="web",
            metadata={"display_name": f"doc-{idx}"},
        )
        for idx in range(pending_count)
    ]
    db_path = data_dir() / "documents" / "documents.db"

    workers = 8
    barrier = threading.Barrier(workers)
    results: list[object] = [None] * workers
    errors: list[BaseException] = []

    def _claim(idx: int) -> None:
        try:
            worker_store = DocumentStore(
                key_adapter=InMemoryKeyAdapter.from_seed(seed),
                db_path=db_path,
            )
            worker_store.reload_key()
            barrier.wait(timeout=10)
            results[idx] = worker_store.claim_next_job()
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=_claim, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors
    claimed = [item for item in results if item is not None]
    assert len(claimed) == 1
    owner = claimed[0]
    assert owner.document_id == receipts[0].id
    assert owner.attempts == 1

    first_job = store.get_job(receipts[0].id)
    assert first_job is not None and first_job.state == "running"
    assert first_job.attempts == 1
    if pending_count == 2:
        second_job = store.get_job(receipts[1].id)
        assert second_job is not None and second_job.state == "pending"
        assert second_job.attempts == 0


def test_processor_enforces_single_worker_no_parallel_jobs():
    seed = b"s2c-no-parallel-seed"
    store, _ = _make_ready_store(seed)
    first = store.ingest(CANARY_ORIGINAL, mime="application/pdf", source_kind="web")
    second = store.ingest(CANARY_ORIGINAL, mime="application/pdf", source_kind="web")
    db_path = data_dir() / "documents" / "documents.db"

    entered = threading.Event()
    release = threading.Event()
    active_count = 0
    max_active = 0
    guard = threading.Lock()

    def _gated_ocr(_data: bytes, _mime: str) -> OCRResult:
        nonlocal active_count, max_active
        with guard:
            active_count += 1
            max_active = max(max_active, active_count)
        entered.set()
        assert release.wait(timeout=10)
        with guard:
            active_count -= 1
        return _ocr_result(PASSPORT_OCR_TEXT)

    processor = DocumentProcessor(store, ocr_backend=CallableOCRBackend(_gated_ocr))
    other_store = DocumentStore(
        key_adapter=InMemoryKeyAdapter.from_seed(seed), db_path=db_path
    )
    other_store.reload_key()
    other_processor = DocumentProcessor(
        other_store,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_OCR_TEXT}),
    )

    first_outcome: list[ProcessingOutcome | None] = []
    t = threading.Thread(target=lambda: first_outcome.append(processor.run_one()))
    t.start()
    assert entered.wait(timeout=10)

    # Same processor AND a separate processor instance both refuse parallel execution
    # AND refuse stealing the live claim via recovery.
    assert processor.run_one() is None
    assert processor.recover_on_startup() == ()
    assert other_processor.run_one() is None
    assert other_processor.recover_on_startup() == ()
    assert other_store.recover_running_jobs() == ()

    release.set()
    t.join(timeout=10)

    assert max_active == 1
    assert len(first_outcome) == 1 and first_outcome[0] is not None
    assert first_outcome[0].document_id == first.id
    assert first_outcome[0].document_state == "ready"

    # Once first job completes, second job is claimed and processed.
    second_outcome = other_processor.run_one()
    assert second_outcome is not None
    assert second_outcome.document_id == second.id
    assert second_outcome.document_state == "ready"


# ---------------------------------------------------------------------------
# 9. Finish CAS / version & job conflict leaves no partial doc/job update
# ---------------------------------------------------------------------------


def test_finish_version_and_job_conflicts_leave_no_partial_update():
    store, _ = _make_ready_store(b"s2c-cas-conflict-seed")
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "initial"},
    )
    claim = store.claim_next_job()
    assert claim is not None and claim.document_version == 1 and claim.attempts == 1

    # Concurrent writer bumps document version 1 -> 2 while job is running.
    v2 = store.update_content(
        receipt.id,
        expected_version=1,
        metadata={"display_name": "operator-v2"},
    )
    assert v2.version == 2

    # complete_job with stale version raises VersionConflictError with zero partial updates.
    with pytest.raises(VersionConflictError) as comp_err:
        store.complete_job(
            receipt.id,
            expected_version=1,
            expected_attempts=1,
            metadata={"display_name": "stale-worker"},
            text="stale ocr",
            state="ready",
            review_state="none",
        )
    assert str(comp_err.value) == "version_conflict"

    # fail_job (both retryable and terminal codes) with stale version leaves no partial update.
    for error_code in ("ocr_timeout", "corrupt_pdf"):
        with pytest.raises(VersionConflictError):
            store.fail_job(
                receipt.id,
                expected_version=1,
                expected_attempts=1,
                error_code=error_code,
            )

    doc_after = store.open_document(receipt.id)
    job_after = store.get_job(receipt.id)
    assert doc_after.summary.version == 2
    assert doc_after.summary.state == "processing"
    assert doc_after.summary.last_error_code is None
    assert doc_after.metadata == {"display_name": "operator-v2"}
    assert doc_after.text is None
    assert job_after is not None and job_after.state == "running"
    assert job_after.attempts == 1

    # Wrong attempt count raises JobConflictError and leaves both tables intact.
    with pytest.raises(JobConflictError) as att_err:
        store.complete_job(
            receipt.id,
            expected_version=2,
            expected_attempts=99,
            metadata={"display_name": "bad-attempt"},
            text="bad",
            state="ready",
            review_state="none",
        )
    assert str(att_err.value) == "job_conflict"
    assert store.get_summary(receipt.id).version == 2  # type: ignore[union-attr]
    assert store.get_job(receipt.id).state == "running"  # type: ignore[union-attr]

    # Finish cleanly with matching v2 + attempt 1, then verify second finish gets JobConflictError.
    finished = store.complete_job(
        receipt.id,
        expected_version=2,
        expected_attempts=1,
        metadata={"display_name": "final-v3"},
        text="final text",
        state="ready",
        review_state="none",
    )
    assert finished.document.version == 3 and finished.job.state == "done"
    with pytest.raises(JobConflictError):
        store.fail_job(
            receipt.id,
            expected_version=3,
            expected_attempts=1,
            error_code="ocr_timeout",
        )


@pytest.mark.parametrize("ocr_mode", ["ok", "terminal_error", "unexpected_crash"])
def test_processor_run_one_version_conflict_mid_ocr_releases_job_and_continues_queue(
    ocr_mode: str, caplog
):
    caplog.set_level(logging.DEBUG)
    store, _ = _make_ready_store(f"s2c-mid-cas-{ocr_mode}".encode())
    first = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "v1", "original_filename": CANARY_FILENAME},
    )
    second = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "unrelated-doc"},
    )

    operator_meta = {
        "display_name": "concurrent-operator-v2",
        "original_filename": CANARY_FILENAME,
        "category": "lease",
        "confirmations": {"category": True},
    }
    operator_updated_at: list[str] = []

    def _mutating_ocr(_data: bytes, _mime: str) -> OCRResult:
        updated = store.update_content(
            first.id,
            expected_version=1,
            metadata=operator_meta,
            state="needs_review",
            review_state="reviewed",
        )
        operator_updated_at.append(updated.updated_at)
        if ocr_mode == "terminal_error":
            raise OCRError("corrupt_pdf")
        if ocr_mode == "unexpected_crash":
            raise RuntimeError(f"MID-CONFLICT-CRASH {CANARY_CLASSIFIER_SECRET}")
        return _ocr_result(PASSPORT_OCR_TEXT)

    processor = DocumentProcessor(store, ocr_backend=CallableOCRBackend(_mutating_ocr))
    with pytest.raises(VersionConflictError) as exc:
        processor.run_one()
    assert str(exc.value) == "version_conflict"
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    formatted = "".join(traceback.format_exception(exc.value)).encode()
    _assert_no_canaries(formatted, extra=(b"MID-CONFLICT-CRASH",))

    # Operator's v2 document update is preserved verbatim; job is requeued without burning an attempt.
    opened = store.open_document(first.id)
    job = store.get_job(first.id)
    assert opened.summary.version == 2
    assert opened.summary.state == "needs_review"
    assert opened.summary.review_state == "reviewed"
    assert opened.summary.last_error_code is None
    assert opened.summary.updated_at == operator_updated_at[0]
    assert opened.metadata == operator_meta
    assert opened.text is None
    assert job is not None
    assert job.state == "pending"
    assert job.attempts == 0
    assert job.started_at is None

    # Later run claims the current v2 document (preserving operator-confirmed fields)
    # and then processes unrelated pending work without being blocked.
    healthy_processor = DocumentProcessor(
        store, ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_OCR_TEXT})
    )
    first_outcome = healthy_processor.run_one()
    assert first_outcome == ProcessingOutcome(
        document_id=first.id,
        document_state="ready",
        review_state="none",
        document_version=3,
        job_state="done",
        attempts=1,
        error_code=None,
    )
    first_after = store.open_document(first.id)
    assert first_after.metadata["display_name"] == "concurrent-operator-v2"
    assert first_after.metadata["category"] == "lease"
    assert first_after.metadata["confirmations"]["category"] is True
    assert first_after.text == PASSPORT_OCR_TEXT

    second_outcome = healthy_processor.run_one()
    assert second_outcome == ProcessingOutcome(
        document_id=second.id,
        document_state="ready",
        review_state="none",
        document_version=2,
        job_state="done",
        attempts=1,
        error_code=None,
    )
    assert healthy_processor.run_one() is None

    db_path = data_dir() / "documents" / "documents.db"
    _assert_no_canaries(_checkpoint_and_read_all_db_bytes(db_path))
    _assert_logs_and_obj_clean(
        caplog,
        objs=(first_outcome, second_outcome),
        extra=(b"MID-CONFLICT-CRASH",),
    )


# ---------------------------------------------------------------------------
# 10. Failure injection at every document/job publish step rolls back cleanly
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("target_table", ["documents", "document_jobs"])
@pytest.mark.parametrize(
    "operation",
    ["complete", "fail_retry", "fail_terminal", "recover_requeue", "recover_max"],
)
def test_failure_injection_at_each_publish_step_rolls_back_atomically(
    operation: str, target_table: str
):
    store, _ = _make_ready_store(f"s2c-fi-{operation}-{target_table}".encode())
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "before-publish"},
    )
    db_path = data_dir() / "documents" / "documents.db"

    if operation == "recover_max":
        for _ in range(MAX_JOB_ATTEMPTS - 1):
            c = store.claim_next_job()
            assert c is not None
            store.fail_job(
                receipt.id,
                expected_version=1,
                expected_attempts=c.attempts,
                error_code="ocr_timeout",
            )

    claim = store.claim_next_job()
    assert claim is not None

    before_doc = store.open_document(receipt.id)
    before_job = store.get_job(receipt.id)
    assert before_job is not None and before_job.state == "running"

    trig_name = f"fi_{operation}_{target_table}"
    _install_abort_trigger(
        db_path,
        name=trig_name,
        table=target_table,
        message=f"injected {target_table} failure",
    )

    with pytest.raises(
        sqlite3.IntegrityError, match=f"injected {target_table} failure"
    ):
        if operation == "complete":
            store.complete_job(
                receipt.id,
                expected_version=claim.document_version,
                expected_attempts=claim.attempts,
                metadata={"display_name": "should-roll-back"},
                text="should roll back",
                state="ready",
                review_state="none",
            )
        elif operation == "fail_retry":
            store.fail_job(
                receipt.id,
                expected_version=claim.document_version,
                expected_attempts=claim.attempts,
                error_code="ocr_timeout",
            )
        elif operation == "fail_terminal":
            store.fail_job(
                receipt.id,
                expected_version=claim.document_version,
                expected_attempts=claim.attempts,
                error_code="corrupt_pdf",
            )
        else:
            store.recover_running_jobs()

    _drop_trigger(db_path, trig_name)

    after_doc = store.open_document(receipt.id)
    after_job = store.get_job(receipt.id)
    assert after_doc.summary == before_doc.summary
    assert after_doc.original == before_doc.original
    assert after_doc.metadata == before_doc.metadata
    assert after_doc.text == before_doc.text
    assert after_job == before_job


def test_processor_run_one_rolls_back_on_job_publish_failure_injection():
    store, _ = _make_ready_store(b"s2c-proc-fi")
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "pre-run"},
    )
    db_path = data_dir() / "documents" / "documents.db"

    def _injecting_ocr(_data: bytes, _mime: str) -> OCRResult:
        _install_abort_trigger(
            db_path,
            name="fail_job_done_update",
            table="document_jobs",
            message="injected job done abort",
        )
        return _ocr_result(PASSPORT_OCR_TEXT)

    processor = DocumentProcessor(store, ocr_backend=CallableOCRBackend(_injecting_ocr))
    with pytest.raises(sqlite3.IntegrityError, match="injected job done abort"):
        processor.run_one()

    _drop_trigger(db_path, "fail_job_done_update")
    doc = store.open_document(receipt.id)
    job = store.get_job(receipt.id)
    assert doc.summary.version == 1
    assert doc.summary.state == "processing"
    assert doc.text is None
    assert doc.metadata == {"display_name": "pre-run"}
    assert job is not None and job.state == "running" and job.attempts == 1


# ---------------------------------------------------------------------------
# 11. Duplicate source still creates and runs exactly one job
# ---------------------------------------------------------------------------


def test_duplicate_source_before_during_and_after_processing_keeps_one_job():
    store, _ = _make_ready_store(b"s2c-dup-source-seed")
    first = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="imessage",
        source_ref=CANARY_SOURCE_REF,
        metadata={"display_name": CANARY_DISPLAY},
    )
    dup_before = store.ingest(
        b"%PDF-1.4\n% RETRY-BEFORE\n%%EOF\n",
        mime="application/pdf",
        source_kind="imessage",
        source_ref=CANARY_SOURCE_REF,
    )
    assert dup_before.created is False and dup_before.id == first.id

    dup_during_ids: list[tuple[str, bool]] = []

    def _ocr_with_mid_duplicate(_data: bytes, _mime: str) -> OCRResult:
        dup_mid = store.ingest(
            b"%PDF-1.4\n% RETRY-DURING\n%%EOF\n",
            mime="application/pdf",
            source_kind="imessage",
            source_ref=CANARY_SOURCE_REF,
        )
        dup_during_ids.append((dup_mid.id, dup_mid.created))
        return _ocr_result(PASSPORT_OCR_TEXT)

    ocr = CallableOCRBackend(_ocr_with_mid_duplicate)
    processor = DocumentProcessor(store, ocr_backend=ocr)
    outcome = processor.run_one()
    assert outcome is not None and outcome.document_id == first.id
    assert outcome.document_state == "ready"
    assert dup_during_ids == [(first.id, False)]

    dup_after = store.ingest(
        b"%PDF-1.4\n% RETRY-AFTER\n%%EOF\n",
        mime="application/pdf",
        source_kind="imessage",
        source_ref=CANARY_SOURCE_REF,
    )
    assert dup_after.created is False
    assert dup_after.id == first.id
    assert dup_after.state == "ready"
    assert dup_after.version == 2

    # Still exactly one document, one done job, and OCR ran once.
    assert processor.run_one() is None
    assert ocr.calls == 1
    db_path = data_dir() / "documents" / "documents.db"
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone() == (1,)
        assert conn.execute("SELECT COUNT(*) FROM document_jobs").fetchone() == (1,)


# ---------------------------------------------------------------------------
# 12. Vault readiness, corruption fail-closed, and input validation hygiene
# ---------------------------------------------------------------------------


def test_locked_vault_refuses_claim_without_burning_attempts_and_corruption_fails_closed():
    store, adapter = _make_ready_store(b"s2c-locked-corrupt-seed")
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"original_filename": CANARY_FILENAME},
    )

    # Lock key: claim & run_one fail closed without mutating the pending job.
    adapter.set_unavailable("keychain_locked")
    store.reload_key()
    processor = DocumentProcessor(
        store, ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_OCR_TEXT})
    )
    with pytest.raises(VaultNotReadyError) as locked_err:
        processor.run_one()
    assert str(locked_err.value) == "key_unavailable"
    job = store.get_job(receipt.id)
    assert job is not None and job.state == "pending" and job.attempts == 0

    # Restore key, then tamper with original ciphertext: run_one MUST fail closed
    # with VaultCorruptionError (never masked as processing_failed).
    restored_adapter = InMemoryKeyAdapter.from_seed(b"s2c-locked-corrupt-seed")
    db_path = data_dir() / "documents" / "documents.db"
    live_store = DocumentStore(key_adapter=restored_adapter, db_path=db_path)
    live_store.initialize()
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT original_ciphertext FROM documents WHERE id = ?", (receipt.id,)
        ).fetchone()
        mutated = bytearray(row[0])
        mutated[-1] ^= 0xFF
        conn.execute(
            "UPDATE documents SET original_ciphertext = ? WHERE id = ?",
            (bytes(mutated), receipt.id),
        )
        conn.commit()

    live_processor = DocumentProcessor(
        live_store, ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_OCR_TEXT})
    )
    with pytest.raises(VaultCorruptionError) as corrupt_err:
        live_processor.run_one()
    assert str(corrupt_err.value) == "vault_corrupted"


def test_store_publish_rejects_invalid_codes_and_states_without_canary_leak():
    store, _ = _make_ready_store(b"s2c-validation-seed")
    receipt = store.ingest(CANARY_ORIGINAL, mime="application/pdf", source_kind="web")
    claim = store.claim_next_job()
    assert claim is not None

    canary = "PRIVATE-VALIDATION-CANARY-7712"
    with pytest.raises(ValueError) as bad_code:
        store.fail_job(
            receipt.id,
            expected_version=claim.document_version,
            expected_attempts=claim.attempts,
            error_code=canary,
        )
    assert canary not in str(bad_code.value)
    assert canary not in repr(bad_code.value)

    with pytest.raises(InvalidIntakeError) as bad_state:
        store.complete_job(
            receipt.id,
            expected_version=claim.document_version,
            expected_attempts=claim.attempts,
            metadata={},
            text="ok",
            state=canary,  # type: ignore[arg-type]
            review_state="none",
        )
    assert str(bad_state.value) == "invalid_state"
    assert canary not in repr(bad_state.value)

    with pytest.raises(InvalidIntakeError) as mismatched_review:
        store.complete_job(
            receipt.id,
            expected_version=claim.document_version,
            expected_attempts=claim.attempts,
            metadata={},
            text="ok",
            state="ready",
            review_state="pending",
        )
    assert str(mismatched_review.value) == "invalid_review_state"

    with pytest.raises(RulesInputError) as bad_locale:
        DocumentProcessor(
            store,
            ocr_backend=FakeOCRBackend(),
            locale=canary,
        )
    assert str(bad_locale.value) == "invalid_locale"
    assert canary not in repr(bad_locale.value)


# ---------------------------------------------------------------------------
# 13. Blocker 1: Cross-process worker lease blocks recovery/claim & releases on death/errors
# ---------------------------------------------------------------------------


def _spawn_gated_worker_process(
    db_path: Path,
    key_seed_hex: str,
    *,
    ocr_text: str = PASSPORT_OCR_TEXT,
) -> subprocess.Popen[str]:
    script = """
import json
import os
import sys
from pathlib import Path
from nm_svc_documents import (
    DocumentProcessor,
    DocumentStore,
    InMemoryKeyAdapter,
    OCRResult,
    PageOCR,
)

db_path = Path(os.environ["TEST_DB_PATH"])
seed = bytes.fromhex(os.environ["TEST_KEY_SEED_HEX"])
ocr_text = os.environ["TEST_OCR_TEXT"]
store = DocumentStore(key_adapter=InMemoryKeyAdapter.from_seed(seed), db_path=db_path)
store.initialize()

class GatedOCR:
    def recognize(self, data, mime, **kwargs):
        sys.stdout.write("ENTERED\\n")
        sys.stdout.flush()
        line = sys.stdin.readline()
        if line.strip() != "PROCEED":
            sys.exit(2)
        return OCRResult(
            mime=mime,
            page_count=1,
            pages=(PageOCR(1, "fake", ocr_text, 0.97, 3.0),),
            text=ocr_text,
            truncated=False,
            elapsed_ms=3.5,
            peak_rss_mb=32.0,
            backend="fake",
        )

processor = DocumentProcessor(store, ocr_backend=GatedOCR())
outcome = processor.run_one()
payload = None if outcome is None else {
    "document_id": outcome.document_id,
    "document_state": outcome.document_state,
    "review_state": outcome.review_state,
    "document_version": outcome.document_version,
    "job_state": outcome.job_state,
    "attempts": outcome.attempts,
    "error_code": outcome.error_code,
}
sys.stdout.write("RESULT:" + json.dumps(payload) + "\\n")
sys.stdout.flush()
"""
    env = {
        **os.environ,
        "TEST_DB_PATH": str(db_path),
        "TEST_KEY_SEED_HEX": key_seed_hex,
        "TEST_OCR_TEXT": ocr_text,
    }
    return subprocess.Popen(
        [sys.executable, "-c", script],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _run_probe_process(
    db_path: Path,
    key_seed_hex: str,
    *,
    ocr_text: str = PASSPORT_OCR_TEXT,
    run_after_recover: bool = True,
) -> dict[str, object]:
    script = """
import json
import os
from pathlib import Path
from nm_svc_documents import (
    DocumentProcessor,
    DocumentStore,
    FakeOCRBackend,
    InMemoryKeyAdapter,
)

db_path = Path(os.environ["TEST_DB_PATH"])
seed = bytes.fromhex(os.environ["TEST_KEY_SEED_HEX"])
ocr_text = os.environ["TEST_OCR_TEXT"]
run_after = os.environ["TEST_RUN_AFTER"] == "1"

store = DocumentStore(key_adapter=InMemoryKeyAdapter.from_seed(seed), db_path=db_path)
store.initialize()
processor = DocumentProcessor(
    store, ocr_backend=FakeOCRBackend({"application/pdf": ocr_text})
)

proc_recovered = processor.recover_on_startup()
store_recovered = store.recover_running_jobs()
outcome = processor.run_one() if run_after else None
second_outcome = processor.run_one() if run_after else None

print(json.dumps({
    "proc_recovered": [
        {
            "document_id": r.document_id,
            "job_state": r.job_state,
            "document_state": r.document_state,
            "review_state": r.review_state,
            "attempts": r.attempts,
            "error_code": r.error_code,
        }
        for r in proc_recovered
    ],
    "store_recovered": [r.document_id for r in store_recovered],
    "outcome": None if outcome is None else {
        "document_id": outcome.document_id,
        "document_state": outcome.document_state,
        "review_state": outcome.review_state,
        "document_version": outcome.document_version,
        "job_state": outcome.job_state,
        "attempts": outcome.attempts,
        "error_code": outcome.error_code,
    },
    "second_outcome": None if second_outcome is None else second_outcome.document_id,
}))
"""
    env = {
        **os.environ,
        "TEST_DB_PATH": str(db_path),
        "TEST_KEY_SEED_HEX": key_seed_hex,
        "TEST_OCR_TEXT": ocr_text,
        "TEST_RUN_AFTER": "1" if run_after_recover else "0",
    }
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return json.loads(proc.stdout.strip())


def _assert_private_empty_worker_lock(db_path: Path) -> Path:
    lock_path = db_path.with_name(f"{db_path.name}.worker.lock")
    assert lock_path.is_file()
    assert not lock_path.is_symlink()
    mode = stat.S_IMODE(lock_path.stat().st_mode)
    assert mode == 0o600
    assert lock_path.read_bytes() == b""
    return lock_path


def test_cross_process_live_lease_blocks_recovery_and_claim_then_finishes_once(caplog):
    caplog.set_level(logging.DEBUG)
    seed = b"s2c-cross-proc-live-seed"
    store, _ = _make_ready_store(seed)
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"original_filename": CANARY_FILENAME},
    )
    db_path = data_dir() / "documents" / "documents.db"

    owner = _spawn_gated_worker_process(db_path, seed.hex())
    try:
        assert owner.stdout is not None and owner.stdin is not None
        ready_line = owner.stdout.readline()
        assert ready_line.strip() == "ENTERED", (
            owner.stderr.read() if owner.stderr else ""
        )

        _assert_private_empty_worker_lock(db_path)

        # Snapshot running row before second process probes.
        job_before = store.get_job(receipt.id)
        doc_before = store.get_summary(receipt.id)
        assert job_before is not None and job_before.state == "running"
        assert job_before.attempts == 1 and job_before.started_at is not None
        assert doc_before is not None and doc_before.state == "processing"
        assert doc_before.last_error_code is None

        # A separate live process MUST see busy on recovery + claim and MUST NOT mutate DB.
        probe = _run_probe_process(db_path, seed.hex())
        assert probe == {
            "proc_recovered": [],
            "store_recovered": [],
            "outcome": None,
            "second_outcome": None,
        }

        # Parent process (also separate from child owner) also sees busy without DB mutation.
        parent_proc = DocumentProcessor(
            store, ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_OCR_TEXT})
        )
        assert parent_proc.recover_on_startup() == ()
        assert store.recover_running_jobs() == ()
        assert parent_proc.run_one() is None

        assert store.get_job(receipt.id) == job_before
        assert store.get_summary(receipt.id) == doc_before

        # Let live owner finish cleanly.
        owner.stdin.write("PROCEED\n")
        owner.stdin.flush()
        result_line = owner.stdout.readline()
        rc = owner.wait(timeout=15)
        assert rc == 0, owner.stderr.read() if owner.stderr else ""
        assert result_line.startswith("RESULT:")
        outcome = json.loads(result_line.removeprefix("RESULT:"))
        assert outcome == {
            "document_id": receipt.id,
            "document_state": "ready",
            "review_state": "none",
            "document_version": 2,
            "job_state": "done",
            "attempts": 1,
            "error_code": None,
        }
    finally:
        if owner.poll() is None:
            owner.kill()
            owner.wait(timeout=10)
        for pipe in (owner.stdin, owner.stdout, owner.stderr):
            if pipe is not None:
                pipe.close()

    assert owner.returncode == 0
    _assert_private_empty_worker_lock(db_path)

    # After owner exits, a fresh process sees nothing to recover and no duplicate work.
    after_probe = _run_probe_process(db_path, seed.hex())
    assert after_probe == {
        "proc_recovered": [],
        "store_recovered": [],
        "outcome": None,
        "second_outcome": None,
    }
    _assert_no_canaries(_checkpoint_and_read_all_db_bytes(db_path))
    _assert_logs_and_obj_clean(caplog)


def test_cross_process_hard_kill_releases_lease_and_restart_recovers_once(caplog):
    caplog.set_level(logging.DEBUG)
    seed = b"s2c-cross-proc-kill-seed"
    store, _ = _make_ready_store(seed)
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"original_filename": CANARY_FILENAME},
    )
    db_path = data_dir() / "documents" / "documents.db"

    owner = _spawn_gated_worker_process(db_path, seed.hex())
    try:
        assert owner.stdout is not None
        ready_line = owner.stdout.readline()
        assert ready_line.strip() == "ENTERED", (
            owner.stderr.read() if owner.stderr else ""
        )

        _assert_private_empty_worker_lock(db_path)

        # While owner is alive, another separate process cannot recover or claim.
        busy_probe = _run_probe_process(db_path, seed.hex())
        assert busy_probe == {
            "proc_recovered": [],
            "store_recovered": [],
            "outcome": None,
            "second_outcome": None,
        }

        # Hard-kill owner (SIGKILL); OS releases the flock immediately.
        owner.kill()
        rc = owner.wait(timeout=10)
        assert rc < 0
    finally:
        if owner.poll() is None:
            owner.kill()
            owner.wait(timeout=10)
        for pipe in (owner.stdin, owner.stdout, owner.stderr):
            if pipe is not None:
                pipe.close()

    # Fresh separate process recovers the orphaned claim and processes it exactly once.
    restart_probe = _run_probe_process(db_path, seed.hex())
    assert restart_probe == {
        "proc_recovered": [
            {
                "document_id": receipt.id,
                "job_state": "pending",
                "document_state": "processing",
                "review_state": "none",
                "attempts": 1,
                "error_code": RECOVERY_ERROR_CODE,
            }
        ],
        "store_recovered": [],
        "outcome": {
            "document_id": receipt.id,
            "document_state": "ready",
            "review_state": "none",
            "document_version": 2,
            "job_state": "done",
            "attempts": 2,
            "error_code": None,
        },
        "second_outcome": None,
    }

    _assert_private_empty_worker_lock(db_path)
    _assert_no_canaries(_checkpoint_and_read_all_db_bytes(db_path))
    _assert_logs_and_obj_clean(caplog)


def test_worker_locks_released_on_every_exception(tmp_path):
    seed = b"s2c-lock-release-exc-seed"
    store, adapter = _make_ready_store(seed)
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"original_filename": CANARY_FILENAME},
    )
    db_path = data_dir() / "documents" / "documents.db"

    def _assert_cross_process_lease_free() -> None:
        probe = _run_probe_process(db_path, seed.hex(), run_after_recover=False)
        assert probe["outcome"] is None

    # 1. VaultNotReadyError releases both in-process lock and flock.
    adapter.set_unavailable("keychain_locked")
    store.reload_key()
    processor = DocumentProcessor(
        store, ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_OCR_TEXT})
    )
    with pytest.raises(VaultNotReadyError):
        processor.run_one()
    _assert_cross_process_lease_free()

    # Restore key.
    store = DocumentStore(
        key_adapter=InMemoryKeyAdapter.from_seed(seed), db_path=db_path
    )
    store.initialize()

    # 2. VersionConflictError releases both locks (and requeues job).
    def _bump_version(_data: bytes, _mime: str) -> OCRResult:
        store.update_content(
            receipt.id,
            expected_version=1,
            metadata={"display_name": "v2"},
        )
        return _ocr_result(PASSPORT_OCR_TEXT)

    conflict_proc = DocumentProcessor(
        store, ocr_backend=CallableOCRBackend(_bump_version)
    )
    with pytest.raises(VersionConflictError):
        conflict_proc.run_one()
    _assert_cross_process_lease_free()

    # 3. sqlite3.IntegrityError during complete_job releases both locks.
    def _abort_on_finish(_data: bytes, _mime: str) -> OCRResult:
        _install_abort_trigger(
            db_path,
            name="fi_lock_release_complete",
            table="document_jobs",
            message="abort complete",
        )
        return _ocr_result(PASSPORT_OCR_TEXT)

    abort_proc = DocumentProcessor(
        store, ocr_backend=CallableOCRBackend(_abort_on_finish)
    )
    with pytest.raises(sqlite3.IntegrityError, match="abort complete"):
        abort_proc.run_one()

    # 4. sqlite3.IntegrityError during recover_on_startup releases both locks.
    with pytest.raises(sqlite3.IntegrityError, match="abort complete"):
        abort_proc.recover_on_startup()
    _drop_trigger(db_path, "fi_lock_release_complete")

    # Another process can now acquire the lease and recover cleanly.
    recovered_probe = _run_probe_process(db_path, seed.hex(), run_after_recover=False)
    assert len(recovered_probe["proc_recovered"]) == 1  # type: ignore[arg-type]

    # 5. VaultCorruptionError during open_document releases both locks cleanly.
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT original_ciphertext FROM documents WHERE id = ?", (receipt.id,)
        ).fetchone()
        mutated = bytearray(row[0])
        mutated[-1] ^= 0xFF
        conn.execute(
            "UPDATE documents SET original_ciphertext = ? WHERE id = ?",
            (bytes(mutated), receipt.id),
        )
        conn.commit()
    corrupt_proc = DocumentProcessor(
        store, ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_OCR_TEXT})
    )
    with pytest.raises(VaultCorruptionError):
        corrupt_proc.run_one()
    # Cross-process lease is free and recovers the interrupted claim.
    after_corrupt = _run_probe_process(db_path, seed.hex(), run_after_recover=False)
    assert len(after_corrupt["proc_recovered"]) == 1  # type: ignore[arg-type]

    # 6. Pre-existing permissive lock file (0o644) is tightened to 0o600 and stays empty,
    #    and a distinct DB in the same directory has an independent lock.
    db_a = tmp_path / "scoped" / "alpha.db"
    db_b = tmp_path / "scoped" / "beta.db"
    store_a, _ = _make_ready_store(b"s2c-scope-a", db_path=db_a)
    store_b, _ = _make_ready_store(b"s2c-scope-b", db_path=db_b)
    rec_b = store_b.ingest(CANARY_ORIGINAL, mime="application/pdf", source_kind="web")
    lock_a = db_a.with_name(f"{db_a.name}.worker.lock")
    lock_a.write_bytes(b"")
    os.chmod(lock_a, 0o644)
    with store_a.try_worker_lease() as got_a:
        assert got_a is True
        _assert_private_empty_worker_lock(db_a)
        # Holding db_a's lease must not block db_b in the same directory.
        proc_b = DocumentProcessor(
            store_b, ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_OCR_TEXT})
        )
        out_b = proc_b.run_one()
        assert out_b is not None and out_b.document_id == rec_b.id
        assert out_b.document_state == "ready"
        _assert_private_empty_worker_lock(db_b)

    # 7. Holding the cross-process lease directly (as during startup recovery)
    #    causes a separate process's run_one() and recover_on_startup() to return busy
    #    with zero DB mutation.
    db_c = tmp_path / "scoped" / "gamma.db"
    seed_c = b"s2c-scope-c"
    store_c, _ = _make_ready_store(seed_c, db_path=db_c)
    rec_c = store_c.ingest(CANARY_ORIGINAL, mime="application/pdf", source_kind="web")
    job_c_before = store_c.get_job(rec_c.id)
    with store_c.try_worker_lease() as got_c:
        assert got_c is True
        busy_c = _run_probe_process(db_c, seed_c.hex())
        assert busy_c == {
            "proc_recovered": [],
            "store_recovered": [],
            "outcome": None,
            "second_outcome": None,
        }
        assert store_c.get_job(rec_c.id) == job_c_before

    # 8. Symlink at lock path fails closed with OSError without leaking lock or following link.
    isolated_db = tmp_path / "sym-test" / "documents.db"
    isolated_store, _ = _make_ready_store(b"s2c-symlink-lock", db_path=isolated_db)
    lock_path = isolated_db.with_name(f"{isolated_db.name}.worker.lock")
    target = tmp_path / "outside-target"
    lock_path.symlink_to(target)
    sym_proc = DocumentProcessor(
        isolated_store,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_OCR_TEXT}),
    )
    with pytest.raises(OSError):
        sym_proc.run_one()
    assert not target.exists()
    # Removing the symlink lets the exact same processor instance acquire cleanly.
    lock_path.unlink()
    assert sym_proc.run_one() is None
    _assert_private_empty_worker_lock(isolated_db)


# ---------------------------------------------------------------------------
# 14. Blocker 2: Fixed 3-attempt policy, no caller overrides/aliases/4th attempt
# ---------------------------------------------------------------------------


def test_fixed_retry_policy_rejects_caller_overrides_and_forbids_fourth_attempt():
    store, _ = _make_ready_store(b"s2c-fixed-policy-seed")
    receipt = store.ingest(CANARY_ORIGINAL, mime="application/pdf", source_kind="web")

    for target in (
        DocumentProcessor.__init__,
        DocumentStore.claim_next_job,
        DocumentStore.recover_running_jobs,
        DocumentStore.fail_job,
        DocumentStore.release_job_on_conflict,
    ):
        sig = inspect.signature(target)
        assert "max_attempts" not in sig.parameters
        assert "retryable" not in sig.parameters
        for param in sig.parameters.values():
            assert param.kind not in (
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            )

    with pytest.raises(TypeError):
        DocumentProcessor(store, ocr_backend=FakeOCRBackend(), max_attempts=5)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        store.claim_next_job(max_attempts=5)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        store.recover_running_jobs(max_attempts=5)  # type: ignore[call-arg]

    claim = store.claim_next_job()
    assert claim is not None and claim.attempts == 1
    with pytest.raises(TypeError):
        store.fail_job(
            receipt.id,
            expected_version=claim.document_version,
            expected_attempts=claim.attempts,
            error_code="ocr_timeout",
            retryable=True,  # type: ignore[call-arg]
        )
    with pytest.raises(TypeError):
        store.fail_job(
            receipt.id,
            expected_version=claim.document_version,
            expected_attempts=claim.attempts,
            error_code="ocr_timeout",
            max_attempts=5,  # type: ignore[call-arg]
        )

    # Attempt 1 retryable error -> requeues to pending.
    f1 = store.fail_job(
        receipt.id,
        expected_version=claim.document_version,
        expected_attempts=claim.attempts,
        error_code="ocr_timeout",
    )
    assert f1.job.state == "pending" and f1.job.attempts == 1

    # Attempt 2 crash recovery -> requeues to pending.
    c2 = store.claim_next_job()
    assert c2 is not None and c2.attempts == 2
    rec2 = store.recover_running_jobs()
    assert len(rec2) == 1 and rec2[0].job_state == "pending" and rec2[0].attempts == 2

    # Attempt 3 retryable error -> terminal failed; NO 4th attempt is ever possible.
    c3 = store.claim_next_job()
    assert c3 is not None and c3.attempts == MAX_JOB_ATTEMPTS
    f3 = store.fail_job(
        receipt.id,
        expected_version=c3.document_version,
        expected_attempts=c3.attempts,
        error_code="processing_failed",
    )
    assert f3.job.state == "failed" and f3.job.attempts == MAX_JOB_ATTEMPTS
    assert f3.document.state == "failed" and f3.document.review_state == "pending"
    assert store.claim_next_job() is None

    processor = DocumentProcessor(
        store, ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_OCR_TEXT})
    )
    assert processor.recover_on_startup() == ()
    assert processor.run_one() is None

    # Even if a row is forced back to pending with attempts == MAX_JOB_ATTEMPTS,
    # claim_next_job and processor.run_one still forbid a 4th attempt.
    db_path = data_dir() / "documents" / "documents.db"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "UPDATE document_jobs SET state = 'pending' WHERE document_id = ?",
            (receipt.id,),
        )
        conn.commit()
    assert store.claim_next_job() is None
    assert processor.run_one() is None


@pytest.mark.parametrize("code", sorted(TERMINAL_OCR_ERROR_CODES))
def test_store_fail_job_derives_terminal_failure_without_retryable_flag(code: str):
    store, _ = _make_ready_store(f"s2c-store-term-{code}".encode())
    receipt = store.ingest(CANARY_ORIGINAL, mime="application/pdf", source_kind="web")
    claim = store.claim_next_job()
    assert claim is not None
    finished = store.fail_job(
        receipt.id,
        expected_version=claim.document_version,
        expected_attempts=claim.attempts,
        error_code=code,
    )
    assert finished.job.state == "failed"
    assert finished.job.attempts == 1
    assert finished.document.state == "failed"
    assert finished.document.review_state == "pending"
    assert finished.document.last_error_code == code
    assert store.claim_next_job() is None


# ---------------------------------------------------------------------------
# 15. Blocker 3: Atomic conflict release, attempt preservation & fail-closed
# ---------------------------------------------------------------------------


def test_store_release_job_on_conflict_requeues_decrements_and_preserves_document(
    caplog,
):
    caplog.set_level(logging.DEBUG)
    store, _ = _make_ready_store(b"s2c-release-store-seed")
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "v1", "original_filename": CANARY_FILENAME},
    )
    claim = store.claim_next_job()
    assert claim is not None and claim.attempts == 1

    operator_meta = {"display_name": "op-v2", "original_filename": CANARY_FILENAME}
    v2 = store.update_content(
        receipt.id,
        expected_version=1,
        metadata=operator_meta,
        text=CANARY_PASSPORT_TOKEN,
        state="ready",
        review_state="reviewed",
    )
    before_doc = store.open_document(receipt.id)

    released = store.release_job_on_conflict(receipt.id, expected_attempts=1)
    assert released.document_id == receipt.id
    assert released.state == "pending"
    assert released.attempts == 0
    assert released.started_at is None

    # Document row is completely untouched (state/review_state/metadata/text/version/updated_at).
    after_doc = store.open_document(receipt.id)
    assert after_doc.summary == before_doc.summary
    assert after_doc.summary.version == v2.version == 2
    assert after_doc.metadata == operator_meta
    assert after_doc.text == CANARY_PASSPORT_TOKEN

    # Releasing a non-running job, wrong attempts, or invalid/canary doc_id fails closed.
    canary_id = "PRIVATE-RELEASE-CANARY-8821"
    for bad_id, bad_att in (
        (receipt.id, 0),
        (receipt.id, 1),
        (receipt.id, -1),
        (receipt.id, True),
        (canary_id, 1),
    ):
        with pytest.raises(JobConflictError) as err:
            store.release_job_on_conflict(bad_id, expected_attempts=bad_att)  # type: ignore[arg-type]
        assert str(err.value) == "job_conflict"
        assert canary_id not in repr(err.value)

    # Decrement is bounded at 0 even if a running row already has attempts == 0.
    db_path = data_dir() / "documents" / "documents.db"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "UPDATE document_jobs SET state = 'running', attempts = 0, started_at = '2026-01-01T00:00:00Z' "
            "WHERE document_id = ?",
            (receipt.id,),
        )
        conn.commit()
    bounded = store.release_job_on_conflict(receipt.id, expected_attempts=0)
    assert bounded.state == "pending"
    assert bounded.attempts == 0
    assert bounded.started_at is None

    # Failure injection on document_jobs rolls back release_job_on_conflict atomically.
    c_fi = store.claim_next_job()
    assert c_fi is not None and c_fi.attempts == 1
    before_fi_job = store.get_job(receipt.id)
    _install_abort_trigger(
        db_path,
        name="fi_release_conflict_job",
        table="document_jobs",
        message="injected release abort",
    )
    with pytest.raises(sqlite3.IntegrityError, match="injected release abort"):
        store.release_job_on_conflict(receipt.id, expected_attempts=1)
    _drop_trigger(db_path, "fi_release_conflict_job")
    assert store.get_job(receipt.id) == before_fi_job

    _assert_logs_and_obj_clean(
        caplog, objs=(released, bounded), extra=(canary_id.encode(),)
    )


def test_processor_conflict_on_third_attempt_does_not_burn_final_attempt():
    store, _ = _make_ready_store(b"s2c-third-attempt-cas-seed")
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "v1"},
    )

    calls = {"n": 0}

    def _ocr(_data: bytes, _mime: str) -> OCRResult:
        calls["n"] += 1
        if calls["n"] in (1, 2):
            raise OCRError("ocr_timeout")
        if calls["n"] == 3:
            store.update_content(
                receipt.id,
                expected_version=1,
                metadata={"display_name": "operator-before-final-attempt"},
            )
        return _ocr_result(PASSPORT_OCR_TEXT)

    processor = DocumentProcessor(store, ocr_backend=CallableOCRBackend(_ocr))
    out1 = processor.run_one()
    out2 = processor.run_one()
    assert out1 is not None and out1.job_state == "pending" and out1.attempts == 1
    assert out2 is not None and out2.job_state == "pending" and out2.attempts == 2

    # Attempt 3 hits VersionConflictError -> releases back to pending with attempts == 2.
    with pytest.raises(VersionConflictError):
        processor.run_one()
    job_mid = store.get_job(receipt.id)
    assert job_mid is not None and job_mid.state == "pending" and job_mid.attempts == 2
    assert job_mid.started_at is None

    # Final attempt 3 is still available and completes cleanly against v2.
    out3 = processor.run_one()
    assert out3 == ProcessingOutcome(
        document_id=receipt.id,
        document_state="ready",
        review_state="none",
        document_version=3,
        job_state="done",
        attempts=MAX_JOB_ATTEMPTS,
        error_code=None,
    )
    assert (
        store.open_metadata(receipt.id)["display_name"]
        == "operator-before-final-attempt"
    )


def test_processor_pre_ocr_version_conflict_releases_job_without_running_ocr(
    monkeypatch,
):
    store, _ = _make_ready_store(b"s2c-pre-ocr-cas-seed")
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "v1"},
    )

    real_open = store.open_document
    bumped = {"done": False}

    def _racy_open(doc_id: str):
        if not bumped["done"]:
            bumped["done"] = True
            store.update_content(
                doc_id,
                expected_version=1,
                metadata={"display_name": "racy-v2"},
            )
        return real_open(doc_id)

    monkeypatch.setattr(store, "open_document", _racy_open)
    ocr = CallableOCRBackend(lambda _data, _mime: _ocr_result(PASSPORT_OCR_TEXT))
    processor = DocumentProcessor(store, ocr_backend=ocr)

    with pytest.raises(VersionConflictError) as exc:
        processor.run_one()
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    assert ocr.calls == 0

    job = store.get_job(receipt.id)
    assert job is not None and job.state == "pending" and job.attempts == 0
    assert job.started_at is None

    # Next run claims v2 and succeeds.
    outcome = processor.run_one()
    assert outcome == ProcessingOutcome(
        document_id=receipt.id,
        document_state="ready",
        review_state="none",
        document_version=3,
        job_state="done",
        attempts=1,
        error_code=None,
    )
    assert ocr.calls == 1
    assert store.open_metadata(receipt.id)["display_name"] == "racy-v2"


@pytest.mark.parametrize("tamper_mode", ["version_and_job_changed", "job_only_changed"])
def test_processor_conflict_when_release_itself_conflicts_fails_closed(
    tamper_mode: str,
):
    seed = f"s2c-release-conflict-{tamper_mode}".encode()
    store, _ = _make_ready_store(seed)
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "v1"},
    )
    db_path = data_dir() / "documents" / "documents.db"

    def _tampering_ocr(_data: bytes, _mime: str) -> OCRResult:
        if tamper_mode == "version_and_job_changed":
            store.update_content(
                receipt.id,
                expected_version=1,
                metadata={"display_name": "operator-v2"},
            )
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "UPDATE document_jobs SET state = 'done', started_at = NULL "
                "WHERE document_id = ?",
                (receipt.id,),
            )
            conn.commit()
        return _ocr_result(PASSPORT_OCR_TEXT)

    processor = DocumentProcessor(store, ocr_backend=CallableOCRBackend(_tampering_ocr))
    with pytest.raises(JobConflictError) as exc:
        processor.run_one()
    assert str(exc.value) == "job_conflict"
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None

    # Document & job remain untouched (fail closed) and locks were released.
    job = store.get_job(receipt.id)
    assert job is not None and job.state == "done" and job.attempts == 1
    opened = store.open_document(receipt.id)
    if tamper_mode == "version_and_job_changed":
        assert opened.summary.version == 2
        assert opened.metadata == {"display_name": "operator-v2"}
    else:
        assert opened.summary.version == 1
        assert opened.metadata == {"display_name": "v1"}
    assert processor.run_one() is None


# ---------------------------------------------------------------------------
# 10. R1 reprocess preservation, retry budget, cancellation, restart & trash race
# ---------------------------------------------------------------------------


def test_reprocess_preserves_confirmed_fields_replaces_index_and_blocks_incompatible_proposals(
    tmp_path,
):
    from nm_svc_documents import DocumentStateError

    db_path = tmp_path / "r1-reprocess-preserve.db"
    store, _ = _make_ready_store(b"r1-reproc-preserve", db_path=db_path)

    # Initial ingest + process with passport OCR text.
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={
            "display_name": "Original Passport Title",
            "original_filename": CANARY_FILENAME,
        },
    )
    proc_v1 = DocumentProcessor(
        store,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_OCR_TEXT}),
    )
    out1 = proc_v1.run_one()
    assert out1 is not None and out1.document_state == "ready"
    assert [i.id for i in store.list_documents({"q": CANARY_PASSPORT_TOKEN}).items] == [
        receipt.id
    ]

    # Operator overrides category='other', clears expiry_date=None (explicitly confirmed absent),
    # sets issue_date='2022-02-02', adds tags, disables reminders.
    corrected = store.correct_document(
        receipt.id,
        expected_version=out1.document_version,
        correction={
            "display_name": "Confirmed Manual Note",
            "category": "other",
            "issue_date": "2022-02-02",
            "expiry_date": None,
            "tags": ["manual-override"],
            "reminders_enabled": False,
        },
    )
    assert corrected.metadata.confirmations.to_dict() == {
        "category": True,
        "issue_date": True,
        "expiry_date": True,
        "tax_year": False,
    }

    # Queue reprocess: clears old OCR text/terms & machine fields while keeping confirmed values.
    reproc = store.reprocess_document(receipt.id, expected_version=corrected.version)
    assert reproc.document.state == "processing"
    assert reproc.document.review_state == "none"
    assert reproc.document.last_error_code is None
    assert reproc.job.state == "pending"
    assert reproc.job.attempts == 0
    # Cannot queue a second reprocess while already pending.
    with pytest.raises(DocumentStateError) as dup_err:
        store.reprocess_document(receipt.id, expected_version=reproc.document.version)
    assert dup_err.value.code == "document_processing"
    # Old OCR token removed from blind index immediately; confirmed/operator metadata stays indexed.
    assert store.list_documents({"q": CANARY_PASSPORT_TOKEN}).items == ()
    assert [i.id for i in store.list_documents({"q": "manual override"}).items] == [
        receipt.id
    ]

    # Run processor with fresh OCR text that still looks like a passport (conflicting category & expiry).
    new_token = "FRESHREPROCESSTOKEN6612"
    new_ocr = PASSPORT_OCR_TEXT.replace(CANARY_PASSPORT_TOKEN, new_token)
    proc_v2 = DocumentProcessor(
        store, ocr_backend=FakeOCRBackend({"application/pdf": new_ocr})
    )
    out2 = proc_v2.run_one()
    assert out2 is not None and out2.document_id == receipt.id

    final = store.get_document(receipt.id)
    # Operator-confirmed category='other', issue_date='2022-02-02', expiry_date=None all survived!
    assert final.metadata.display_name == "Confirmed Manual Note"
    assert final.metadata.tags == ("manual-override",)
    assert final.metadata.reminders_enabled is False
    assert final.metadata.category == "other"
    assert final.metadata.issue_date == "2022-02-02"
    assert final.metadata.expiry_date is None
    assert final.metadata.tax_year is None
    assert final.metadata.confirmations.category is True
    assert final.metadata.confirmations.issue_date is True
    assert final.metadata.confirmations.expiry_date is True
    # Blind index updated to new OCR text + preserved metadata; old OCR token remains absent.
    assert store.list_documents({"q": CANARY_PASSPORT_TOKEN}).items == ()
    assert [i.id for i in store.list_documents({"q": f"{new_token} manual"}).items] == [
        receipt.id
    ]


def test_reprocess_resets_retry_budget_and_handles_cancel_and_restart_recovery(
    tmp_path,
):
    from nm_svc_documents import ProcessingCancelledError

    db_path = tmp_path / "r1-reprocess-lifecycle.db"
    store, _ = _make_ready_store(b"r1-reproc-lifecycle", db_path=db_path)

    # 1. Document fails all 3 attempts with retryable ocr_timeout -> terminal failed.
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "Flaky Scan"},
    )

    def _always_timeout(_data: bytes, _mime: str) -> OCRResult:
        raise OCRError("ocr_timeout")

    failing_proc = DocumentProcessor(
        store, ocr_backend=CallableOCRBackend(_always_timeout)
    )
    for _ in range(MAX_JOB_ATTEMPTS):
        failing_proc.run_one()
    failed = store.get_document(receipt.id)
    assert failed.state == "failed"
    assert failed.review_state == "pending"
    assert failed.last_error_code == "ocr_timeout"
    assert failed.job_state == "failed"
    assert failed.job_attempts == MAX_JOB_ATTEMPTS

    # Operator confirms category='lease' even while failed, then triggers reprocess.
    confirmed = store.correct_document(
        receipt.id,
        expected_version=failed.version,
        correction={"category": "lease", "expiry_date": "2034-01-01"},
    )
    assert confirmed.state == "failed"
    assert confirmed.review_state == "reviewed"

    queued = store.reprocess_document(receipt.id, expected_version=confirmed.version)
    assert queued.document.state == "processing"
    assert queued.document.last_error_code is None
    assert queued.job.state == "pending"
    assert queued.job.attempts == 0

    # 2. Mid-reprocess cancellation releases claim cleanly without consuming an attempt.
    class _CancellingOCR:
        def __init__(self, processor_ref: list[DocumentProcessor]) -> None:
            self._ref = processor_ref
            self.cancelled = False

        def cancel(self) -> None:
            self.cancelled = True

        def reset_cancel(self) -> None:
            self.cancelled = False

        def recognize(
            self,
            _data: bytes,
            _mime: str,
            **_kwargs: object,
        ) -> OCRResult:
            self._ref[0].cancel()
            raise ProcessingCancelledError()

    proc_box: list[DocumentProcessor] = []
    cancel_proc = DocumentProcessor(store, ocr_backend=_CancellingOCR(proc_box))
    proc_box.append(cancel_proc)
    with pytest.raises(ProcessingCancelledError):
        cancel_proc.run_one()
    after_cancel_job = store.get_job(receipt.id)
    assert after_cancel_job is not None
    assert after_cancel_job.state == "pending"
    assert after_cancel_job.attempts == 0

    # 3. Simulated crash mid-reprocess (claimed running job) recovered on startup, then
    # retryable failure on attempt 2, then success on attempt 3 with fresh index!
    claim = store.claim_next_job()
    assert claim is not None and claim.attempts == 1
    recovered = DocumentProcessor(
        store, ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_OCR_TEXT})
    ).recover_on_startup()
    assert len(recovered) == 1
    assert recovered[0].document_id == receipt.id
    assert recovered[0].job_state == "pending"
    assert recovered[0].error_code == RECOVERY_ERROR_CODE

    attempts_seen = 0

    def _fail_once_then_succeed(_data: bytes, _mime: str) -> OCRResult:
        nonlocal attempts_seen
        attempts_seen += 1
        if attempts_seen == 1:
            raise OCRError("render_failed")
        return _ocr_result("RESIDENTIAL LEASE AGREEMENT RECOVEREDTOKEN9981")

    retry_proc = DocumentProcessor(
        store, ocr_backend=CallableOCRBackend(_fail_once_then_succeed)
    )
    out_retry = retry_proc.run_one()
    assert (
        out_retry is not None
        and out_retry.job_state == "pending"
        and out_retry.attempts == 2
    )
    out_done = retry_proc.run_one()
    assert (
        out_done is not None and out_done.job_state == "done" and out_done.attempts == 3
    )

    final = store.get_document(receipt.id)
    assert final.metadata.category == "lease"
    assert final.metadata.expiry_date == "2034-01-01"
    assert final.metadata.confirmations.category is True
    assert final.metadata.confirmations.expiry_date is True
    assert [i.id for i in store.list_documents({"q": "recoveredtoken9981"}).items] == [
        receipt.id
    ]


def test_trash_during_processing_conflicts_releases_skips_then_completes_after_restore(
    tmp_path,
):
    db_path = tmp_path / "r1-trash-race.db"
    store, _ = _make_ready_store(b"r1-trash-race", db_path=db_path)

    doc1 = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "Race Doc"},
    )
    doc2 = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "Other Active Doc"},
    )

    trashed_holder: list[int] = []

    def _trash_mid_ocr(_data: bytes, _mime: str) -> OCRResult:
        if not trashed_holder:
            trashed = store.trash_document(doc1.id, expected_version=doc1.version)
            trashed_holder.append(trashed.version)
        return _ocr_result(PASSPORT_OCR_TEXT)

    proc = DocumentProcessor(store, ocr_backend=CallableOCRBackend(_trash_mid_ocr))
    with pytest.raises(VersionConflictError):
        proc.run_one()

    # Conflict released doc1's job back to pending (attempts=0); doc1 is trashed so next run processes doc2!
    doc1_job = store.get_job(doc1.id)
    assert (
        doc1_job is not None and doc1_job.state == "pending" and doc1_job.attempts == 0
    )

    out2 = proc.run_one()
    assert out2 is not None and out2.document_id == doc2.id and out2.job_state == "done"
    # No active pending jobs remain while doc1 is trashed.
    assert proc.run_one() is None

    # Restoring doc1 allows the worker to process and index doc1 cleanly.
    store.restore_document(doc1.id, expected_version=trashed_holder[0])
    out1 = proc.run_one()
    assert out1 is not None and out1.document_id == doc1.id and out1.job_state == "done"
    assert doc1.id in {
        i.id for i in store.list_documents({"q": CANARY_PASSPORT_TOKEN}).items
    }
