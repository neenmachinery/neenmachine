"""Focused workflow, concurrency, crash-recovery, CAS, rollback, and privacy tests (NM-268 S2c).

Uses in-memory fake keys, fake OCR/classifier seams, synthetic bytes, and isolated
scratch SQLite databases only. Never touches macOS Keychain, live data, or network.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import subprocess
import sys
import threading
import traceback
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path

import nm_svc_documents
import nm_svc_documents.errors as docs_errors
import nm_svc_documents.processor as docs_processor
import nm_svc_documents.rules as docs_rules
import nm_svc_documents.store as docs_store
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

WORKTREE_ROOT = Path(__file__).resolve().parents[3]
DOCUMENTS_SRC = WORKTREE_ROOT / "services" / "documents" / "src" / "nm_svc_documents"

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
# 1. Worktree import proof & error taxonomy invariants
# ---------------------------------------------------------------------------


def test_processor_imports_resolve_to_this_worktree():
    for module in (
        nm_svc_documents,
        docs_errors,
        docs_processor,
        docs_rules,
        docs_store,
    ):
        assert module.__file__ is not None
        resolved = Path(module.__file__).resolve()
        assert resolved.is_relative_to(DOCUMENTS_SRC), (
            f"{module.__name__} loaded outside worktree: {resolved}"
        )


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

    # Same processor AND a separate processor instance both refuse parallel execution.
    assert processor.run_one() is None
    assert other_processor.run_one() is None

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

    # fail_job (both retryable and terminal) with stale version also leaves no partial update.
    for retryable in (True, False):
        with pytest.raises(VersionConflictError):
            store.fail_job(
                receipt.id,
                expected_version=1,
                expected_attempts=1,
                error_code="ocr_timeout" if retryable else "corrupt_pdf",
                retryable=retryable,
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
            retryable=True,
        )


@pytest.mark.parametrize("ocr_fails", [False, True])
def test_processor_run_one_version_conflict_mid_ocr_leaves_no_partial_update(
    ocr_fails: bool,
):
    store, _ = _make_ready_store(f"s2c-mid-cas-{ocr_fails}".encode())
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "v1"},
    )

    def _mutating_ocr(_data: bytes, _mime: str) -> OCRResult:
        store.update_content(
            receipt.id,
            expected_version=1,
            metadata={"display_name": "concurrent-operator-v2"},
        )
        if ocr_fails:
            raise OCRError("corrupt_pdf")
        return _ocr_result(PASSPORT_OCR_TEXT)

    processor = DocumentProcessor(store, ocr_backend=CallableOCRBackend(_mutating_ocr))
    with pytest.raises(VersionConflictError) as exc:
        processor.run_one()
    assert str(exc.value) == "version_conflict"
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None

    opened = store.open_document(receipt.id)
    job = store.get_job(receipt.id)
    assert opened.summary.version == 2
    assert opened.summary.state == "processing"
    assert opened.summary.last_error_code is None
    assert opened.metadata == {"display_name": "concurrent-operator-v2"}
    assert opened.text is None
    assert job is not None and job.state == "running" and job.attempts == 1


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
                retryable=True,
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
                retryable=True,
            )
        elif operation == "fail_terminal":
            store.fail_job(
                receipt.id,
                expected_version=claim.document_version,
                expected_attempts=claim.attempts,
                error_code="corrupt_pdf",
                retryable=False,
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
            retryable=True,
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
