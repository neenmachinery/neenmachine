"""Focused concurrency, process lifecycle, cancellation, and app-wiring tests (NM-268 S2e).

All tests run strictly offline using synthetic payloads, in-memory fake keys,
isolated scratch directories, and scratch helper subprocesses only. Never touches
macOS Keychain, live data directories, running services, or network.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import closing, suppress
from pathlib import Path
from typing import Any

import httpx2
import nm_svc_documents.app as docs_app
import pytest
from fastapi.testclient import TestClient
from nm_core.config import log_dir
from nm_core.errors import SafeError
from nm_core.keychain import UnsupportedPlatformKeyAdapter
from nm_svc_documents import (
    DEFAULT_ERROR_BACKOFF_SECONDS,
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_STOP_TIMEOUT_SECONDS,
    MAX_JOB_ATTEMPTS,
    RECOVERY_ERROR_CODE,
    CancellableOCRBackend,
    DocumentProcessor,
    DocumentStore,
    FakeOCRBackend,
    InMemoryKeyAdapter,
    OCRError,
    OCRResult,
    PageOCR,
    ProcessingCancelledError,
    ProcessingRunner,
    SubprocessOCRBackend,
    UnsupportedPlatformOCRBackend,
    VaultError,
    VaultNotReadyError,
    is_cancellable_ocr_backend,
    run_ocr_subprocess,
)
from nm_svc_documents.ocr import WIRE_SCHEMA_VERSION
from nm_svc_documents.rules import classify_pages

INTAKE_URL = "/documents/api/documents"

CANARY_PDF = b"%PDF-1.4\n% SYNTHETIC-S2E-RUNNER-CANARY-5519-DO-NOT-LEAK\n%%EOF\n"
CANARY_EXT_ID = "imsg-s2e-canary-ext-7741"
CANARY_TOKEN = "S2ECANARYPASSPORTTOKEN8821"
CANARY_EXC = "S2E-PRIVATE-EXCEPTION-CANARY-9932"
CANARY_STDOUT = "S2E-PRIVATE-STDOUT-CANARY-6610"
CANARY_STDERR = "S2E-PRIVATE-STDERR-CANARY-4418"

PASSPORT_TEXT = (
    "CANADA\n"
    "PASSPORT / PASSEPORT\n"
    f"Surname / Nom: {CANARY_TOKEN}\n"
    "Nationality / Nationalité: CANADIAN\n"
    "Date of issue / Date de délivrance\n"
    "14 MAY / MAI 2021\n"
    "Date of expiry / Date d'expiration\n"
    "14 MAY / MAI 2031\n"
)

ALL_CANARIES: tuple[bytes, ...] = (
    b"SYNTHETIC-S2E-RUNNER-CANARY-5519",
    CANARY_EXT_ID.encode("utf-8"),
    CANARY_TOKEN.encode("utf-8"),
    CANARY_EXC.encode("utf-8"),
    CANARY_STDOUT.encode("utf-8"),
    CANARY_STDERR.encode("utf-8"),
)

# Scratch OCR subprocess script used to verify real OS process-group kill,
# descendant cleanup, pipe draining, zombie reaping, and valid wire output.
_SCRATCH_OCR_WORKER_CODE = r"""
import json, os, signal, subprocess, sys, time
from pathlib import Path

mode = sys.argv[1]
spec = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))

if spec.get("pid_file"):
    Path(spec["pid_file"]).write_text(str(os.getpid()), encoding="utf-8")

raw = sys.stdin.buffer.read()

if mode == "block_with_descendants":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    gc_script = (
        "import os, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "ggc = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'],\n"
        "    stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stderr\n"
        ")\n"
        "Path(sys.argv[1]).write_text(str(ggc.pid), encoding='utf-8')\n"
        "time.sleep(60)\n"
    )
    gc = subprocess.Popen(
        [sys.executable, "-c", gc_script, spec["great_grandchild_pid_file"]],
        stdin=subprocess.DEVNULL,
        stdout=sys.stdout,
        stderr=sys.stderr,
    )
    Path(spec["grandchild_pid_file"]).write_text(str(gc.pid), encoding="utf-8")
    # Wait until great-grandchild PID is also written before signaling ready.
    ggc_path = Path(spec["great_grandchild_pid_file"])
    deadline = time.monotonic() + 5.0
    while not ggc_path.exists() or not ggc_path.read_text(encoding="utf-8").strip():
        if time.monotonic() > deadline:
            break
        time.sleep(0.01)
    sys.stdout.write('{"partial":"' + spec["stdout_canary"])
    sys.stdout.flush()
    sys.stderr.write("blocked stderr " + spec["stderr_canary"] + "\n")
    sys.stderr.flush()
    Path(spec["ready_file"]).write_text("READY", encoding="utf-8")
    time.sleep(60)
    raise SystemExit(0)

if mode == "ok_passport":
    payload = {
        "schema_version": 1,
        "mime": "application/pdf",
        "page_count": 1,
        "pages": [
            {
                "page_number": 1,
                "source": "embedded",
                "text": spec["text"],
                "confidence": 1.0,
                "elapsed_ms": 2.0,
            }
        ],
        "text": spec["text"],
        "truncated": False,
        "elapsed_ms": 3.0,
        "peak_rss_mb": 20.0,
        "backend": "pyobjc",
    }
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()
    raise SystemExit(0)

if mode == "ok_passport_with_live_descendants":
    gc_script = (
        "import signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "ggc = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'],\n"
        "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL\n"
        ")\n"
        "Path(sys.argv[1]).write_text(str(ggc.pid), encoding='utf-8')\n"
        "time.sleep(60)\n"
    )
    gc = subprocess.Popen(
        [sys.executable, "-c", gc_script, spec["great_grandchild_pid_file"]],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    Path(spec["grandchild_pid_file"]).write_text(str(gc.pid), encoding="utf-8")
    ggc_path = Path(spec["great_grandchild_pid_file"])
    deadline = time.monotonic() + 5.0
    while not ggc_path.exists() or not ggc_path.read_text(encoding="utf-8").strip():
        if time.monotonic() > deadline:
            break
        time.sleep(0.01)
    payload = {
        "schema_version": 1,
        "mime": "application/pdf",
        "page_count": 1,
        "pages": [
            {
                "page_number": 1,
                "source": "embedded",
                "text": spec["text"],
                "confidence": 1.0,
                "elapsed_ms": 2.0,
            }
        ],
        "text": spec["text"],
        "truncated": False,
        "elapsed_ms": 3.0,
        "peak_rss_mb": 20.0,
        "backend": "pyobjc",
    }
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()
    raise SystemExit(0)

raise SystemExit(99)
"""

_LEASE_HOLDER_CODE = r"""
import sys, time
from pathlib import Path
from nm_svc_documents import DocumentStore, InMemoryKeyAdapter

db_path = Path(sys.argv[1])
seed = bytes.fromhex(sys.argv[2])
ready_file = Path(sys.argv[3])
release_file = Path(sys.argv[4])

store = DocumentStore(key_adapter=InMemoryKeyAdapter.from_seed(seed), db_path=db_path)
store.initialize()
with store.try_worker_lease() as acquired:
    if not acquired:
        raise SystemExit(2)
    ready_file.write_text("HELD", encoding="utf-8")
    while not release_file.exists():
        time.sleep(0.01)
"""


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 5.0,
    interval: float = 0.01,
) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _wait_pid_dead(pid: int, *, timeout: float = 2.0) -> bool:
    def _dead() -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return False

    return _wait_until(_dead, timeout=timeout, interval=0.01)


def _runner_threads() -> list[threading.Thread]:
    return [
        t
        for t in threading.enumerate()
        if t.name == "documents-processing-runner" and t.is_alive()
    ]


def _make_ready_store(
    tmp_path: Path,
    *,
    seed: bytes = b"s2e-runner-key-seed",
    db_name: str = "documents.db",
) -> tuple[DocumentStore, InMemoryKeyAdapter, Path]:
    db_path = tmp_path / db_name
    adapter = InMemoryKeyAdapter.from_seed(seed)
    store = DocumentStore(key_adapter=adapter, db_path=db_path)
    store.initialize()
    store.acknowledge_recovery()
    return store, adapter, db_path


def _ocr_result(
    text: str = PASSPORT_TEXT,
    *,
    mime: str = "application/pdf",
) -> OCRResult:
    return OCRResult(
        mime=mime,
        page_count=1,
        pages=(PageOCR(1, "fake", text, 0.99, 2.0),),
        text=text,
        truncated=False,
        elapsed_ms=3.0,
        peak_rss_mb=24.0,
        backend="fake",
    )


def _checkpoint_db_bytes(db_path: Path) -> bytes:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    buf = bytearray()
    for sibling in sorted(db_path.parent.iterdir()):
        if sibling.is_file() and sibling.name.startswith(db_path.name):
            buf.extend(sibling.read_bytes())
    return bytes(buf)


def _non_daemon_runner_threads() -> list[threading.Thread]:
    return [t for t in _runner_threads() if not t.daemon]


def _assert_blob_clean(blob: bytes, needles: tuple[bytes, ...]) -> None:
    lowered = blob.lower()
    for needle in needles:
        assert needle not in blob
        assert needle.lower() not in lowered


def _is_client_log(name: str) -> bool:
    return name in ("httpx2", "httpcore") or name.startswith(("httpx2.", "httpcore."))


def _assert_no_canaries(
    *,
    caplog: pytest.LogCaptureFixture | None = None,
    db_path: Path | None = None,
    extra: tuple[bytes, ...] = (),
) -> None:
    needles = (*ALL_CANARIES, *extra)
    if caplog is not None:
        server_records = [
            rec.getMessage() for rec in caplog.records if not _is_client_log(rec.name)
        ]
        _assert_blob_clean("\n".join(server_records).encode("utf-8"), needles)
    service_log = log_dir() / "documents.log"
    if service_log.exists():
        _assert_blob_clean(service_log.read_bytes(), needles)
    if db_path is not None and db_path.exists():
        _assert_blob_clean(_checkpoint_db_bytes(db_path), needles)


class _CancellableTestOCR:
    """Minimal CancellableOCRBackend mixin for synchronous test doubles."""

    def __init__(self) -> None:
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def reset_cancel(self) -> None:
        self._cancel_event.clear()


def _make_scratch_subprocess_backend(
    tmp_path: Path,
    *,
    mode: str,
    spec: dict[str, Any],
) -> SubprocessOCRBackend:
    worker = tmp_path / "scratch_ocr_worker.py"
    if not worker.exists():
        worker.write_text(_SCRATCH_OCR_WORKER_CODE, encoding="utf-8")
    spec_file = tmp_path / f"ocr-spec-{mode}-{time.monotonic_ns()}.json"
    spec_file.write_text(
        json.dumps(
            {
                "stdout_canary": CANARY_STDOUT,
                "stderr_canary": CANARY_STDERR,
                **spec,
            }
        ),
        encoding="utf-8",
    )
    return SubprocessOCRBackend(
        worker_command=(sys.executable, "-B", str(worker), mode, str(spec_file)),
    )


class _BlockingCancelableOCRBackend:
    """Thread-safe cancellable fake OCR backend for blocking/concurrency tests."""

    def __init__(self, *, text: str = PASSPORT_TEXT) -> None:
        self._text = text
        self._cancel_event = threading.Event()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = 0
        self.ocr_thread_ids: list[int] = []
        self._lock = threading.Lock()

    def cancel(self) -> None:
        self._cancel_event.set()

    def reset_cancel(self) -> None:
        self._cancel_event.clear()

    def recognize(
        self,
        data: bytes,
        mime: str,
        *,
        max_bytes: int = 25 * 1024 * 1024,
        max_pages: int = 100,
        timeout_seconds: float = 300.0,
    ) -> OCRResult:
        with self._lock:
            self.calls += 1
            self.ocr_thread_ids.append(threading.get_ident())
        self.entered.set()
        while not self.release.is_set():
            if self._cancel_event.is_set():
                raise ProcessingCancelledError()
            self._cancel_event.wait(timeout=0.01)
        if self._cancel_event.is_set():
            raise ProcessingCancelledError()
        return _ocr_result(self._text, mime=mime)


# ---------------------------------------------------------------------------
# 1. Startup recovery (orphaned running job -> recovered & processed serially)
# ---------------------------------------------------------------------------


def test_app_startup_recovers_orphaned_running_jobs_and_processes_pending_serially(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    isolated_tmp = tmp_path / "tmpdir"
    isolated_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(isolated_tmp))
    caplog.set_level(logging.DEBUG)

    store, adapter, db_path = _make_ready_store(tmp_path)
    r_orphan = store.ingest(
        CANARY_PDF,
        mime="application/pdf",
        source_kind="web",
        source_ref=f"{CANARY_EXT_ID}-orphan",
    )
    r_exhausted = store.ingest(
        CANARY_PDF,
        mime="application/pdf",
        source_kind="web",
        source_ref=f"{CANARY_EXT_ID}-exhausted",
    )
    r_pending = store.ingest(
        CANARY_PDF,
        mime="application/pdf",
        source_kind="imessage",
        source_ref=f"{CANARY_EXT_ID}-pending",
    )

    # Simulate a previous process crash leaving two orphaned running rows:
    # one below MAX_JOB_ATTEMPTS (requeued and processed) and one at MAX_JOB_ATTEMPTS (terminal failed).
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "UPDATE document_jobs SET state = 'running', attempts = 1, started_at = '2026-01-01T00:00:00Z' "
            "WHERE document_id = ?",
            (r_orphan.id,),
        )
        conn.execute(
            "UPDATE document_jobs SET state = 'running', attempts = ?, started_at = '2026-01-01T00:00:00Z' "
            "WHERE document_id = ?",
            (MAX_JOB_ATTEMPTS, r_exhausted.id),
        )
        conn.commit()

    app = docs_app.create_app(
        key_adapter=adapter,
        db_path=db_path,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_TEXT}),
        poll_interval_seconds=60.0,
    )

    with TestClient(app):
        assert app.state.runner.is_running is True
        assert _wait_until(
            lambda: (
                (s1 := app.state.store.get_summary(r_orphan.id)) is not None
                and s1.state == "ready"
                and (s2 := app.state.store.get_summary(r_exhausted.id)) is not None
                and s2.state == "failed"
                and (s3 := app.state.store.get_summary(r_pending.id)) is not None
                and s3.state == "ready"
            ),
            timeout=5.0,
        )

        # Orphaned job (attempts=1 -> recovered -> claimed attempt=2 -> ready).
        orphan_doc = app.state.store.open_document(r_orphan.id)
        orphan_job = app.state.store.get_job(r_orphan.id)
        assert orphan_doc.summary.state == "ready"
        assert orphan_doc.summary.version == 2
        assert orphan_doc.summary.last_error_code is None
        assert orphan_doc.text == PASSPORT_TEXT
        assert orphan_job is not None
        assert orphan_job.state == "done" and orphan_job.attempts == 2

        # Exhausted orphaned job -> terminal failed with worker_interrupted, never re-attempted.
        exhausted_summary = app.state.store.get_summary(r_exhausted.id)
        exhausted_job = app.state.store.get_job(r_exhausted.id)
        assert exhausted_summary is not None
        assert exhausted_summary.state == "failed"
        assert exhausted_summary.review_state == "pending"
        assert exhausted_summary.last_error_code == RECOVERY_ERROR_CODE
        assert exhausted_job is not None
        assert exhausted_job.state == "failed"
        assert exhausted_job.attempts == MAX_JOB_ATTEMPTS

        # Pending job -> processed cleanly after startup recovery.
        pending_doc = app.state.store.open_document(r_pending.id)
        pending_job = app.state.store.get_job(r_pending.id)
        assert pending_doc.summary.state == "ready"
        assert pending_doc.summary.version == 2
        assert pending_job is not None
        assert pending_job.state == "done" and pending_job.attempts == 1

    assert app.state.runner.is_running is False
    assert _runner_threads() == []
    assert list(isolated_tmp.iterdir()) == []
    _assert_no_canaries(caplog=caplog, db_path=db_path)


# ---------------------------------------------------------------------------
# 2. New successful intake wakes idle runner immediately (+ no lost wakeup)
# ---------------------------------------------------------------------------


def test_new_intake_wakes_idle_runner_immediately_without_waiting_for_poll(
    tmp_path: Path,
):
    _, adapter, db_path = _make_ready_store(tmp_path)
    app = docs_app.create_app(
        key_adapter=adapter,
        db_path=db_path,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_TEXT}),
        poll_interval_seconds=60.0,
    )

    with TestClient(app) as client:
        # Let runner complete startup recovery and park in its 60s idle wait.
        time.sleep(0.08)

        started = time.monotonic()
        resp = client.post(
            INTAKE_URL,
            params={"source": "web", "external_id": CANARY_EXT_ID},
            content=CANARY_PDF,
            headers={"Content-Type": "application/pdf"},
        )
        assert resp.status_code == 202
        assert resp.headers.get("cache-control") == "no-store"
        doc_id = resp.json()["id"]
        assert resp.json() == {"id": doc_id, "status": "processing"}

        assert _wait_until(
            lambda: (
                (s := app.state.store.get_summary(doc_id)) is not None
                and s.state == "ready"
            ),
            timeout=2.0,
        )
        elapsed = time.monotonic() - started
        # Proves immediate intake wake, not the 60-second poll timer.
        assert elapsed < 2.0

        job = app.state.store.get_job(doc_id)
        assert job is not None and job.state == "done" and job.attempts == 1

        # Duplicate intake returns exact 202 processing receipt without re-running OCR.
        dup = client.post(
            INTAKE_URL,
            params={"source": "web", "external_id": CANARY_EXT_ID},
            content=CANARY_PDF,
            headers={"Content-Type": "application/pdf"},
        )
        assert dup.status_code == 202
        assert dup.json() == {"id": doc_id, "status": "processing"}
        job_after_dup = app.state.store.get_job(doc_id)
        assert job_after_dup is not None
        assert job_after_dup.state == "done" and job_after_dup.attempts == 1


def test_wake_arriving_before_run_one_returns_idle_is_never_lost(tmp_path: Path):
    store, _, _ = _make_ready_store(tmp_path)
    processor = DocumentProcessor(
        store,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_TEXT}),
    )
    runner = ProcessingRunner(processor, poll_interval_seconds=60.0)

    first_idle_entered = threading.Event()
    proceed_idle_return = threading.Event()
    real_run_one = processor.run_one
    calls = 0

    def racing_run_one():
        nonlocal calls
        calls += 1
        outcome = real_run_one()
        if calls == 1 and outcome is None:
            # Pause right after discovering queue is empty, before runner sleeps.
            first_idle_entered.set()
            assert proceed_idle_return.wait(timeout=5.0)
        return outcome

    processor.run_one = racing_run_one  # type: ignore[method-assign]
    runner.start()
    try:
        assert first_idle_entered.wait(timeout=5.0)
        # Ingest and call wake() BEFORE racing_run_one returns None.
        receipt = store.ingest(CANARY_PDF, mime="application/pdf", source_kind="web")
        runner.wake()
        proceed_idle_return.set()

        # Runner must NOT sleep for 60s; monotonic _wake_seq wakes it immediately.
        assert _wait_until(
            lambda: (
                (s := store.get_summary(receipt.id)) is not None and s.state == "ready"
            ),
            timeout=2.0,
        )
    finally:
        proceed_idle_return.set()
        runner.stop()


# ---------------------------------------------------------------------------
# 3. One-at-a-time serial processing & single non-daemon runner thread
# ---------------------------------------------------------------------------


def test_runner_processes_multiple_documents_strictly_one_at_a_time_in_fifo_order(
    tmp_path: Path,
):
    _, adapter, db_path = _make_ready_store(tmp_path)

    active = 0
    max_active = 0
    seen_order: list[bytes] = []
    state_lock = threading.Lock()

    class SerialObserverOCR(_CancellableTestOCR):
        def recognize(
            self,
            data: bytes,
            mime: str,
            *,
            max_bytes: int = 25 * 1024 * 1024,
            max_pages: int = 100,
            timeout_seconds: float = 300.0,
        ) -> OCRResult:
            nonlocal active, max_active
            with state_lock:
                active += 1
                max_active = max(max_active, active)
                seen_order.append(data)
            time.sleep(0.03)
            with state_lock:
                active -= 1
            return _ocr_result(PASSPORT_TEXT, mime=mime)

    app = docs_app.create_app(
        key_adapter=adapter,
        db_path=db_path,
        ocr_backend=SerialObserverOCR(),
        poll_interval_seconds=60.0,
    )

    payloads = [f"%PDF-1.4\n% DOC-{idx}\n%%EOF\n".encode("ascii") for idx in range(4)]

    with TestClient(app) as client:
        threads = _runner_threads()
        assert len(threads) == 1
        assert threads[0].daemon is True
        assert _non_daemon_runner_threads() == []

        doc_ids: list[str] = []
        for idx, body in enumerate(payloads):
            resp = client.post(
                INTAKE_URL,
                params={"source": "web", "external_id": f"serial-{idx}"},
                content=body,
                headers={"Content-Type": "application/pdf"},
            )
            assert resp.status_code == 202
            doc_ids.append(resp.json()["id"])

        assert _wait_until(
            lambda: all(
                (s := app.state.store.get_summary(doc_id)) is not None
                and s.state == "ready"
                for doc_id in doc_ids
            ),
            timeout=5.0,
        )
        assert max_active == 1
        assert seen_order == payloads
        assert len(_runner_threads()) == 1

    assert _runner_threads() == []


# ---------------------------------------------------------------------------
# 4. Cross-process lease busy (no stealing; recovers & drains after holder dies)
# ---------------------------------------------------------------------------


def test_cross_process_lease_busy_defers_recovery_and_processing_until_holder_exits(
    tmp_path: Path,
):
    seed = b"s2e-cross-process-lease-seed"
    store, adapter, db_path = _make_ready_store(tmp_path, seed=seed)

    r_orphan = store.ingest(CANARY_PDF, mime="application/pdf", source_kind="web")
    r_pending = store.ingest(CANARY_PDF, mime="application/pdf", source_kind="web")
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "UPDATE document_jobs SET state = 'running', attempts = 1, started_at = '2026-01-01T00:00:00Z' "
            "WHERE document_id = ?",
            (r_orphan.id,),
        )
        conn.commit()

    ready_file = tmp_path / "lease.held"
    release_file = tmp_path / "lease.release"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-c",
            _LEASE_HOLDER_CODE,
            str(db_path),
            seed.hex(),
            str(ready_file),
            str(release_file),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert _wait_until(ready_file.exists, timeout=5.0), (
            holder.stderr.read().decode("utf-8", errors="replace")
            if holder.stderr
            else ""
        )

        ocr_calls = 0

        class CountingOCR(_CancellableTestOCR):
            def recognize(self, data: bytes, mime: str, **_kwargs: Any) -> OCRResult:
                nonlocal ocr_calls
                ocr_calls += 1
                return _ocr_result(PASSPORT_TEXT, mime=mime)

        app = docs_app.create_app(
            key_adapter=adapter,
            db_path=db_path,
            ocr_backend=CountingOCR(),
            poll_interval_seconds=0.05,
        )

        with TestClient(app):
            # While the other process holds the flock, runner must NOT recover or claim.
            time.sleep(0.25)
            orphan_job = store.get_job(r_orphan.id)
            pending_job = store.get_job(r_pending.id)
            assert orphan_job is not None and orphan_job.state == "running"
            assert orphan_job.attempts == 1
            assert pending_job is not None and pending_job.state == "pending"
            assert pending_job.attempts == 0
            assert ocr_calls == 0

            # Hard-kill external lease holder (SIGKILL) -> OS releases flock immediately.
            holder.kill()
            holder.wait(timeout=5.0)

            # Runner now runs deferred startup recovery and processes both jobs serially.
            assert _wait_until(
                lambda: (
                    (s1 := store.get_summary(r_orphan.id)) is not None
                    and s1.state == "ready"
                    and (s2 := store.get_summary(r_pending.id)) is not None
                    and s2.state == "ready"
                ),
                timeout=5.0,
            )
            assert ocr_calls == 2
            done_orphan = store.get_job(r_orphan.id)
            assert done_orphan is not None and done_orphan.attempts == 2
    finally:
        release_file.write_text("STOP", encoding="utf-8")
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=5.0)
        for pipe in (holder.stdout, holder.stderr):
            if pipe is not None:
                pipe.close()


def test_shutdown_while_cross_process_lease_is_busy_is_immediate_and_non_mutating(
    tmp_path: Path,
):
    seed = b"s2e-lease-busy-shutdown-seed"
    store, adapter, db_path = _make_ready_store(tmp_path, seed=seed)
    receipt = store.ingest(CANARY_PDF, mime="application/pdf", source_kind="web")
    job_before = store.get_job(receipt.id)

    ready_file = tmp_path / "lease2.held"
    release_file = tmp_path / "lease2.release"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-c",
            _LEASE_HOLDER_CODE,
            str(db_path),
            seed.hex(),
            str(ready_file),
            str(release_file),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert _wait_until(ready_file.exists, timeout=5.0)
        app = docs_app.create_app(
            key_adapter=adapter,
            db_path=db_path,
            ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_TEXT}),
            poll_interval_seconds=60.0,
        )
        with TestClient(app):
            time.sleep(0.08)
            stop_started = time.monotonic()
        assert time.monotonic() - stop_started < 2.0
        assert store.get_job(receipt.id) == job_before
        assert _runner_threads() == []
    finally:
        release_file.write_text("STOP", encoding="utf-8")
        if holder.poll() is None:
            holder.kill()
        holder.wait(timeout=5.0)
        for pipe in (holder.stdout, holder.stderr):
            if pipe is not None:
                pipe.close()


# ---------------------------------------------------------------------------
# 5. Idle bounded wait / no busy-loop spinning
# ---------------------------------------------------------------------------


def test_idle_runner_parks_without_busy_loop_and_stops_immediately(tmp_path: Path):
    store, _, _ = _make_ready_store(tmp_path)
    processor = DocumentProcessor(
        store,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_TEXT}),
    )

    run_one_calls = 0
    first_idle = threading.Event()
    real_run_one = processor.run_one

    def counted_run_one():
        nonlocal run_one_calls
        run_one_calls += 1
        result = real_run_one()
        first_idle.set()
        return result

    processor.run_one = counted_run_one  # type: ignore[method-assign]
    runner = ProcessingRunner(processor, poll_interval_seconds=60.0)
    runner.start()
    try:
        assert first_idle.wait(timeout=5.0)
        # Wait 0.25s while idle; a busy loop would rack up hundreds/thousands of calls.
        time.sleep(0.25)
        assert run_one_calls == 1
        stop_started = time.monotonic()
        runner.stop()
        assert time.monotonic() - stop_started < 1.0
        assert runner.is_running is False
    finally:
        runner.stop()


# ---------------------------------------------------------------------------
# 6-8. Shutdown cancellation at real OCR blocking point, process-group
#      descendant cleanup, claim restored with attempt NOT consumed & untouched doc
# ---------------------------------------------------------------------------


def test_shutdown_cancels_blocking_ocr_subprocess_kills_descendants_and_restores_claim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    isolated_tmp = tmp_path / "tmpdir"
    isolated_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(isolated_tmp))
    caplog.set_level(logging.DEBUG)

    store, adapter, db_path = _make_ready_store(tmp_path)
    pid_file = tmp_path / "ocr-child.pid"
    gc_pid_file = tmp_path / "ocr-grandchild.pid"
    ggc_pid_file = tmp_path / "ocr-great-grandchild.pid"
    ready_file = tmp_path / "ocr-blocked.ready"

    blocking_backend = _make_scratch_subprocess_backend(
        tmp_path,
        mode="block_with_descendants",
        spec={
            "pid_file": str(pid_file),
            "grandchild_pid_file": str(gc_pid_file),
            "great_grandchild_pid_file": str(ggc_pid_file),
            "ready_file": str(ready_file),
        },
    )

    app = docs_app.create_app(
        key_adapter=adapter,
        db_path=db_path,
        ocr_backend=blocking_backend,
        poll_interval_seconds=60.0,
    )

    with TestClient(app) as client:
        resp = client.post(
            INTAKE_URL,
            params={"source": "imessage", "external_id": CANARY_EXT_ID},
            content=CANARY_PDF,
            headers={"Content-Type": "application/pdf"},
        )
        assert resp.status_code == 202
        doc_id = resp.json()["id"]

        # Wait until child, grandchild, and great-grandchild are all live and blocked in OCR.
        assert _wait_until(ready_file.exists, timeout=5.0)
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
        ggc_pid = int(ggc_pid_file.read_text(encoding="utf-8").strip())
        assert child_pid > 0 and gc_pid > 0 and ggc_pid > 0

        running_job = store.get_job(doc_id)
        assert running_job is not None
        assert running_job.state == "running"
        assert running_job.attempts == 1
        assert running_job.started_at is not None

        # Concurrently update document metadata (v1 -> v2) to prove shutdown cancellation
        # never overwrites operator document content either.
        store.update_content(
            doc_id,
            expected_version=1,
            metadata={
                "category": "passport",
                "confirmations": {"category": True},
            },
        )
        summary_before_shutdown = store.get_summary(doc_id)

        shutdown_started = time.monotonic()

    # Lifespan exit stopped and joined the runner.
    shutdown_elapsed = time.monotonic() - shutdown_started
    assert shutdown_elapsed < 4.0
    assert app.state.runner.is_running is False
    assert _runner_threads() == []

    # Entire process group (child + grandchild + great-grandchild) must be dead and reaped.
    assert _wait_pid_dead(child_pid, timeout=2.0)
    assert _wait_pid_dead(gc_pid, timeout=2.0)
    assert _wait_pid_dead(ggc_pid, timeout=2.0)

    # Claim restored to pending, attempt NOT consumed (1 -> 0), started_at cleared.
    job_after = store.get_job(doc_id)
    assert job_after is not None
    assert job_after.state == "pending"
    assert job_after.attempts == 0
    assert job_after.started_at is None

    # Document row completely untouched: no failure code, no overwrite of operator v2 metadata.
    summary_after = store.get_summary(doc_id)
    assert summary_after == summary_before_shutdown
    assert summary_after is not None
    assert summary_after.state == "processing"
    assert summary_after.review_state == "none"
    assert summary_after.version == 2
    assert summary_after.last_error_code is None
    doc_after = store.open_document(doc_id)
    assert doc_after.original == CANARY_PDF
    assert doc_after.metadata == {
        "category": "passport",
        "confirmations": {"category": True},
    }
    assert doc_after.text is None

    # Cancellation is operational: cannot ever be persisted via fail_job.
    with pytest.raises(ValueError, match="unsupported processing error code"):
        store.fail_job(
            doc_id,
            expected_version=2,
            expected_attempts=1,
            error_code=ProcessingCancelledError().code,
        )

    # Normal restart with a working OCR backend processes the restored job on attempt 1
    # (confirming attempt was not consumed) and preserves confirmed operator fields.
    ok_backend = _make_scratch_subprocess_backend(
        tmp_path,
        mode="ok_passport",
        spec={"text": PASSPORT_TEXT},
    )
    app_restarted = docs_app.create_app(
        key_adapter=adapter,
        db_path=db_path,
        ocr_backend=ok_backend,
        poll_interval_seconds=60.0,
    )
    with TestClient(app_restarted):
        assert _wait_until(
            lambda: (s := store.get_summary(doc_id)) is not None and s.state == "ready",
            timeout=5.0,
        )
        final_job = store.get_job(doc_id)
        final_doc = store.open_document(doc_id)
        assert final_job is not None
        assert final_job.state == "done"
        assert final_job.attempts == 1
        assert final_doc.summary.version == 3
        assert final_doc.metadata["category"] == "passport"
        assert final_doc.metadata["confirmations"]["category"] is True
        assert final_doc.text == PASSPORT_TEXT

    assert list(isolated_tmp.iterdir()) == []
    _assert_no_canaries(caplog=caplog, db_path=db_path)


def test_shutdown_cancellation_on_final_attempt_preserves_final_attempt_and_prior_error_code(
    tmp_path: Path,
):
    store, adapter, db_path = _make_ready_store(tmp_path)
    receipt = store.ingest(CANARY_PDF, mime="application/pdf", source_kind="web")

    # Simulate 2 earlier retryable failures (attempts == 2, last_error_code == 'ocr_timeout').
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "UPDATE document_jobs SET state = 'pending', attempts = 2 WHERE document_id = ?",
            (receipt.id,),
        )
        conn.execute(
            "UPDATE documents SET last_error_code = 'ocr_timeout' WHERE id = ?",
            (receipt.id,),
        )
        conn.commit()

    blocking = _BlockingCancelableOCRBackend()
    app = docs_app.create_app(
        key_adapter=adapter, db_path=db_path, ocr_backend=blocking
    )
    with TestClient(app):
        assert blocking.entered.wait(timeout=5.0)
        running = store.get_job(receipt.id)
        assert running is not None
        assert running.state == "running" and running.attempts == MAX_JOB_ATTEMPTS

    assert not blocking.release.is_set()
    assert not app.state.runner.is_running
    assert _runner_threads() == []

    # Attempt 3 was cancelled operationally -> restored to pending with attempts == 2!
    restored = store.get_job(receipt.id)
    summary = store.get_summary(receipt.id)
    assert restored is not None
    assert restored.state == "pending"
    assert restored.attempts == 2
    assert restored.started_at is None
    assert summary is not None
    assert summary.state == "processing"
    assert summary.last_error_code == "ocr_timeout"

    # Subsequent run succeeds on attempt 3 (final attempt was NOT lost).
    ok_proc = DocumentProcessor(
        store, ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_TEXT})
    )
    outcome = ok_proc.run_one()
    assert outcome is not None
    assert outcome.document_state == "ready"
    assert outcome.job_state == "done"
    assert outcome.attempts == MAX_JOB_ATTEMPTS
    assert outcome.error_code is None


def _assert_pid_files_dead(pid_files: tuple[Path, ...]) -> None:
    for pf in pid_files:
        if pf.exists():
            raw = pf.read_text(encoding="utf-8").strip()
            if raw:
                assert _wait_pid_dead(int(raw), timeout=2.0)


def test_subprocess_ocr_cancel_before_spawn_and_direct_cancel_event_race_safety(
    tmp_path: Path,
):
    # 1. Cancel BEFORE recognize() never spawns a child process.
    pid_file = tmp_path / "never-spawned.pid"
    backend = _make_scratch_subprocess_backend(
        tmp_path,
        mode="ok_passport",
        spec={"pid_file": str(pid_file), "text": PASSPORT_TEXT},
    )
    backend.cancel()
    assert backend.is_cancelled is True
    with pytest.raises(ProcessingCancelledError) as pre_exc:
        backend.recognize(CANARY_PDF, "application/pdf")
    err = pre_exc.value
    assert isinstance(err, VaultError) and isinstance(err, SafeError)
    assert err.code == "processing_cancelled" and str(err) == "processing_cancelled"
    assert err.__cause__ is None and err.__context__ is None
    assert not pid_file.exists()

    # Reset allows normal execution on the exact same backend instance.
    backend.reset_cancel()
    assert backend.is_cancelled is False
    ok = backend.recognize(CANARY_PDF, "application/pdf")
    assert ok.text == PASSPORT_TEXT
    assert pid_file.exists()

    # 2. Direct run_ocr_subprocess(..., cancel_event=ev) kills child + descendants and reaps.
    ev = threading.Event()
    pid2 = tmp_path / "direct-child.pid"
    gc2 = tmp_path / "direct-gc.pid"
    ggc2 = tmp_path / "direct-ggc.pid"
    ready2 = tmp_path / "direct.ready"
    worker = tmp_path / "scratch_ocr_worker.py"
    spec2 = tmp_path / "direct-spec.json"
    spec2.write_text(
        json.dumps(
            {
                "pid_file": str(pid2),
                "grandchild_pid_file": str(gc2),
                "great_grandchild_pid_file": str(ggc2),
                "ready_file": str(ready2),
                "stdout_canary": CANARY_STDOUT,
                "stderr_canary": CANARY_STDERR,
            }
        ),
        encoding="utf-8",
    )

    caught: list[BaseException] = []

    def _run_direct() -> None:
        try:
            run_ocr_subprocess(
                (
                    sys.executable,
                    "-B",
                    str(worker),
                    "block_with_descendants",
                    str(spec2),
                ),
                CANARY_PDF,
                "application/pdf",
                cancel_event=ev,
            )
        except BaseException as exc:  # noqa: BLE001 - capture exact exception in test thread
            caught.append(exc)

    t = threading.Thread(target=_run_direct, daemon=False)
    t.start()
    try:
        assert _wait_until(ready2.exists, timeout=5.0)
        c_pid = int(pid2.read_text(encoding="utf-8").strip())
        g_pid = int(gc2.read_text(encoding="utf-8").strip())
        gg_pid = int(ggc2.read_text(encoding="utf-8").strip())
        ev.set()
        t.join(timeout=5.0)
        assert not t.is_alive()
    finally:
        ev.set()
        t.join(timeout=5.0)
        assert not t.is_alive()

    assert len(caught) == 1 and isinstance(caught[0], ProcessingCancelledError)
    assert caught[0].__cause__ is None and caught[0].__context__ is None
    assert _wait_pid_dead(c_pid, timeout=2.0)
    assert _wait_pid_dead(g_pid, timeout=2.0)
    assert _wait_pid_dead(gg_pid, timeout=2.0)


def test_subprocess_ocr_concurrent_spawn_vs_cancel_race_leaves_zero_survivors(
    tmp_path: Path,
):
    for idx in range(5):
        p_file = tmp_path / f"race-child-{idx}.pid"
        g_file = tmp_path / f"race-gc-{idx}.pid"
        gg_file = tmp_path / f"race-ggc-{idx}.pid"
        r_file = tmp_path / f"race-ready-{idx}.ready"
        race_backend = _make_scratch_subprocess_backend(
            tmp_path,
            mode="block_with_descendants",
            spec={
                "pid_file": str(p_file),
                "grandchild_pid_file": str(g_file),
                "great_grandchild_pid_file": str(gg_file),
                "ready_file": str(r_file),
            },
        )
        race_exc: list[BaseException] = []

        def _invoke(
            b: SubprocessOCRBackend = race_backend,
            errors: list[BaseException] = race_exc,
        ) -> None:
            try:
                b.recognize(CANARY_PDF, "application/pdf")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        th = threading.Thread(target=_invoke, daemon=False)
        th.start()
        try:
            # Deliberately cancel across varied micro-timings (0ms..20ms) around Popen.
            time.sleep(0.005 * idx)
            race_backend.cancel()
        finally:
            race_backend.cancel()
            th.join(timeout=5.0)
            assert not th.is_alive()
        assert len(race_exc) == 1 and isinstance(race_exc[0], ProcessingCancelledError)
        _assert_pid_files_dead((p_file, g_file, gg_file))


def test_run_ocr_subprocess_kills_process_group_and_reaps_on_success_with_live_descendants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    isolated_tmp = tmp_path / "tmpdir-success-pgid"
    isolated_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(isolated_tmp))

    worker = tmp_path / "scratch_ocr_worker.py"
    worker.write_text(_SCRATCH_OCR_WORKER_CODE, encoding="utf-8")

    # 1. Direct run_ocr_subprocess(...) with no controller: worker succeeds (rc=0)
    #    while leaving SIGTERM-ignoring grandchild + great-grandchild alive.
    pid1 = tmp_path / "ok-direct-child.pid"
    gc1 = tmp_path / "ok-direct-gc.pid"
    ggc1 = tmp_path / "ok-direct-ggc.pid"
    spec1 = tmp_path / "ok-direct-spec.json"
    spec1.write_text(
        json.dumps(
            {
                "pid_file": str(pid1),
                "grandchild_pid_file": str(gc1),
                "great_grandchild_pid_file": str(ggc1),
                "text": PASSPORT_TEXT,
            }
        ),
        encoding="utf-8",
    )
    direct_result = run_ocr_subprocess(
        (
            sys.executable,
            "-B",
            str(worker),
            "ok_passport_with_live_descendants",
            str(spec1),
        ),
        CANARY_PDF,
        "application/pdf",
    )
    assert direct_result.text == PASSPORT_TEXT
    assert direct_result.page_count == 1
    assert pid1.exists() and gc1.exists() and ggc1.exists()
    c1 = int(pid1.read_text(encoding="utf-8").strip())
    g1 = int(gc1.read_text(encoding="utf-8").strip())
    gg1 = int(ggc1.read_text(encoding="utf-8").strip())
    assert c1 > 0 and g1 > 0 and gg1 > 0
    assert _wait_pid_dead(c1, timeout=2.0)
    assert _wait_pid_dead(g1, timeout=2.0)
    assert _wait_pid_dead(gg1, timeout=2.0)

    # 2. Through SubprocessOCRBackend (registered controller): worker succeeds and
    #    all descendants in the registered process group are killed before leader reap.
    pid2 = tmp_path / "ok-backend-child.pid"
    gc2 = tmp_path / "ok-backend-gc.pid"
    ggc2 = tmp_path / "ok-backend-ggc.pid"
    backend = _make_scratch_subprocess_backend(
        tmp_path,
        mode="ok_passport_with_live_descendants",
        spec={
            "pid_file": str(pid2),
            "grandchild_pid_file": str(gc2),
            "great_grandchild_pid_file": str(ggc2),
            "text": PASSPORT_TEXT,
        },
    )
    backend_result = backend.recognize(CANARY_PDF, "application/pdf")
    assert backend_result.text == PASSPORT_TEXT
    assert backend.is_cancelled is False
    c2 = int(pid2.read_text(encoding="utf-8").strip())
    g2 = int(gc2.read_text(encoding="utf-8").strip())
    gg2 = int(ggc2.read_text(encoding="utf-8").strip())
    assert c2 > 0 and g2 > 0 and gg2 > 0
    assert _wait_pid_dead(c2, timeout=2.0)
    assert _wait_pid_dead(g2, timeout=2.0)
    assert _wait_pid_dead(gg2, timeout=2.0)
    assert list(isolated_tmp.iterdir()) == []


# ---------------------------------------------------------------------------
# 9. Loop continues after fixed failures & unexpected runner/adapter errors
#    with fixed content-free logging only
# ---------------------------------------------------------------------------


def _assert_doc_job_state(
    store: DocumentStore,
    doc_id: str,
    *,
    doc_state: str,
    job_state: str,
    attempts: int,
    error_code: str | None,
    version: int | None = None,
) -> None:
    summary = store.get_summary(doc_id)
    job = store.get_job(doc_id)
    assert summary is not None
    assert summary.state == doc_state
    assert summary.last_error_code == error_code
    if version is not None:
        assert summary.version == version
    assert job is not None
    assert job.state == job_state
    assert job.attempts == attempts


def test_runner_continues_after_fixed_and_unexpected_errors_with_content_free_logs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(logging.DEBUG)
    store, _adapter, db_path = _make_ready_store(tmp_path)

    doc_terminal = store.ingest(
        b"%PDF-1.4\n% TERMINAL-FAIL\n%%EOF\n",
        mime="application/pdf",
        source_kind="web",
    )
    doc_crash = store.ingest(
        b"%PDF-1.4\n% UNEXPECTED-OCR-CRASH\n%%EOF\n",
        mime="application/pdf",
        source_kind="web",
    )
    doc_ok = store.ingest(
        CANARY_PDF,
        mime="application/pdf",
        source_kind="imessage",
        source_ref=CANARY_EXT_ID,
    )

    class MixedFailureOCR(_CancellableTestOCR):
        def recognize(self, data: bytes, mime: str, **_kwargs: Any) -> OCRResult:
            if b"TERMINAL-FAIL" in data:
                raise OCRError("corrupt_pdf")
            if b"UNEXPECTED-OCR-CRASH" in data:
                raise RuntimeError(f"ocr crash carrying {CANARY_EXC}")
            return _ocr_result(PASSPORT_TEXT, mime=mime)

    processor = DocumentProcessor(store, ocr_backend=MixedFailureOCR())

    # Inject one transient recovery error and two transient runner-level errors
    # (one VaultNotReadyError and one unexpected RuntimeError carrying a canary)
    # to prove the runner logs fixed content-free lines and keeps processing.
    real_recover = processor.try_recover_on_startup
    real_run_one = processor.run_one
    recover_attempts = 0
    step_injections = 0

    def flaky_recover():
        nonlocal recover_attempts
        recover_attempts += 1
        if recover_attempts == 1:
            raise sqlite3.OperationalError(f"recovery busy {CANARY_EXC}")
        return real_recover()

    def flaky_run_one():
        nonlocal step_injections
        step_injections += 1
        if step_injections == 1:
            raise VaultNotReadyError("key_unavailable")
        if step_injections == 2:
            raise RuntimeError(f"adapter exploded with {CANARY_EXC}")
        return real_run_one()

    processor.try_recover_on_startup = flaky_recover  # type: ignore[method-assign]
    processor.run_one = flaky_run_one  # type: ignore[method-assign]

    runner = ProcessingRunner(
        processor,
        poll_interval_seconds=60.0,
        error_backoff_seconds=0.02,
    )
    runner.start()
    try:
        assert _wait_until(
            lambda: (
                (s1 := store.get_summary(doc_terminal.id)) is not None
                and s1.state == "failed"
                and (s2 := store.get_summary(doc_crash.id)) is not None
                and s2.state == "failed"
                and (s3 := store.get_summary(doc_ok.id)) is not None
                and s3.state == "ready"
            ),
            timeout=5.0,
        )
    finally:
        runner.stop()

    _assert_doc_job_state(
        store,
        doc_terminal.id,
        doc_state="failed",
        job_state="failed",
        attempts=1,
        error_code="corrupt_pdf",
    )
    _assert_doc_job_state(
        store,
        doc_crash.id,
        doc_state="failed",
        job_state="failed",
        attempts=MAX_JOB_ATTEMPTS,
        error_code="processing_failed",
    )
    _assert_doc_job_state(
        store,
        doc_ok.id,
        doc_state="ready",
        job_state="done",
        attempts=1,
        error_code=None,
        version=2,
    )

    # Verify fixed content-free log lines were emitted and zero canaries leaked.
    messages = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "documents: runner_recovery_error error_type=OperationalError" in messages
    assert "documents: runner_step_error code=key_unavailable" in messages
    assert "documents: runner_step_error error_type=RuntimeError" in messages
    _assert_no_canaries(caplog=caplog, db_path=db_path)


def test_unexpected_open_document_error_after_claim_fails_durably_and_second_job_progresses(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(logging.DEBUG)
    store, _adapter, db_path = _make_ready_store(tmp_path)

    doc_bad_open = store.ingest(
        b"%PDF-1.4\n% OPEN-FAIL-DOC\n%%EOF\n",
        mime="application/pdf",
        source_kind="web",
        source_ref=f"{CANARY_EXT_ID}-open-fail",
    )
    doc_second = store.ingest(
        CANARY_PDF,
        mime="application/pdf",
        source_kind="imessage",
        source_ref=f"{CANARY_EXT_ID}-second",
    )

    real_open = store.open_document
    open_calls_for_bad = 0

    def failing_open(doc_id: str):
        nonlocal open_calls_for_bad
        if doc_id == doc_bad_open.id:
            open_calls_for_bad += 1
            raise RuntimeError(f"unexpected open failure {CANARY_EXC}")
        return real_open(doc_id)

    store.open_document = failing_open  # type: ignore[method-assign]
    processor = DocumentProcessor(
        store,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_TEXT}),
    )

    # Attempt 1 via direct run_one() durably requeues with fixed processing_failed
    # (never leaves job stuck in 'running' to poison the queue).
    first_outcome = processor.run_one()
    assert first_outcome is not None
    assert first_outcome.document_id == doc_bad_open.id
    assert first_outcome.document_state == "processing"
    assert first_outcome.job_state == "pending"
    assert first_outcome.attempts == 1
    assert first_outcome.error_code == "processing_failed"

    # Runner drains remaining retries for doc_bad_open to terminal failed and
    # immediately progresses to doc_second -> ready.
    runner = ProcessingRunner(
        processor,
        poll_interval_seconds=60.0,
        error_backoff_seconds=0.02,
    )
    runner.start()
    try:
        assert _wait_until(
            lambda: (
                (s1 := store.get_summary(doc_bad_open.id)) is not None
                and s1.state == "failed"
                and (s2 := store.get_summary(doc_second.id)) is not None
                and s2.state == "ready"
            ),
            timeout=5.0,
        )
    finally:
        runner.stop()

    assert open_calls_for_bad == MAX_JOB_ATTEMPTS
    _assert_doc_job_state(
        store,
        doc_bad_open.id,
        doc_state="failed",
        job_state="failed",
        attempts=MAX_JOB_ATTEMPTS,
        error_code="processing_failed",
    )
    bad_summary = store.get_summary(doc_bad_open.id)
    assert bad_summary is not None and bad_summary.review_state == "pending"
    _assert_doc_job_state(
        store,
        doc_second.id,
        doc_state="ready",
        job_state="done",
        attempts=1,
        error_code=None,
        version=2,
    )
    assert _runner_threads() == []
    _assert_no_canaries(caplog=caplog, db_path=db_path)


def test_transient_open_document_unexpected_error_retries_and_recovers_to_ready(
    tmp_path: Path,
):
    store, _adapter, _db_path = _make_ready_store(tmp_path)
    doc_flaky = store.ingest(CANARY_PDF, mime="application/pdf", source_kind="web")
    doc_next = store.ingest(CANARY_PDF, mime="application/pdf", source_kind="web")

    real_open = store.open_document
    attempts_seen = 0

    def transient_open(doc_id: str):
        nonlocal attempts_seen
        if doc_id == doc_flaky.id:
            attempts_seen += 1
            if attempts_seen == 1:
                raise OSError(f"transient open glitch {CANARY_EXC}")
        return real_open(doc_id)

    store.open_document = transient_open  # type: ignore[method-assign]
    processor = DocumentProcessor(
        store,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_TEXT}),
    )
    runner = ProcessingRunner(processor, poll_interval_seconds=60.0)
    runner.start()
    try:
        assert _wait_until(
            lambda: (
                (s1 := store.get_summary(doc_flaky.id)) is not None
                and s1.state == "ready"
                and (s2 := store.get_summary(doc_next.id)) is not None
                and s2.state == "ready"
            ),
            timeout=5.0,
        )
    finally:
        runner.stop()

    _assert_doc_job_state(
        store,
        doc_flaky.id,
        doc_state="ready",
        job_state="done",
        attempts=2,
        error_code=None,
        version=2,
    )
    _assert_doc_job_state(
        store,
        doc_next.id,
        doc_state="ready",
        job_state="done",
        attempts=1,
        error_code=None,
        version=2,
    )
    assert _runner_threads() == []


# ---------------------------------------------------------------------------
# 10. Setup-required & key-unavailable start WITHOUT runner; restart after ack starts it
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "expected_readiness"),
    [
        ("missing_key", "setup_required"),
        ("pre_ack", "setup_required"),
        ("locked_keychain", "key_unavailable"),
        ("unsupported_platform", "key_unavailable"),
        ("wrong_key", "key_unavailable"),
    ],
)
def test_setup_required_and_key_unavailable_start_without_runner_and_intake_disabled(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    mode: str,
    expected_readiness: str,
):
    caplog.set_level(logging.DEBUG)
    db_path = tmp_path / f"{mode}.db"
    pre_doc_id: str | None = None

    if mode == "missing_key":
        adapter = InMemoryKeyAdapter()
    elif mode == "pre_ack":
        adapter = InMemoryKeyAdapter.from_seed(b"s2e-pre-ack-seed")
    elif mode == "locked_keychain":
        # Seed a ready DB with a pending job, then boot with locked key.
        seed = b"s2e-locked-key-seed"
        seeded_store = DocumentStore(
            key_adapter=InMemoryKeyAdapter.from_seed(seed), db_path=db_path
        )
        seeded_store.initialize()
        seeded_store.acknowledge_recovery()
        pre_doc_id = seeded_store.ingest(
            CANARY_PDF, mime="application/pdf", source_kind="web"
        ).id
        adapter = InMemoryKeyAdapter.unavailable("keychain_locked")
    elif mode == "unsupported_platform":
        adapter = UnsupportedPlatformKeyAdapter()
    else:
        seeded_store = DocumentStore(
            key_adapter=InMemoryKeyAdapter.from_seed(b"s2e-orig-key"), db_path=db_path
        )
        seeded_store.initialize()
        seeded_store.acknowledge_recovery()
        pre_doc_id = seeded_store.ingest(
            CANARY_PDF, mime="application/pdf", source_kind="web"
        ).id
        adapter = InMemoryKeyAdapter.from_seed(b"s2e-wrong-key")

    ocr_calls = 0

    class ForbiddenOCR(_CancellableTestOCR):
        def recognize(self, data: bytes, mime: str, **_kwargs: Any) -> OCRResult:
            nonlocal ocr_calls
            ocr_calls += 1
            raise AssertionError("OCR must never run while vault is not ready")

    app = docs_app.create_app(
        key_adapter=adapter,
        db_path=db_path,
        ocr_backend=ForbiddenOCR(),
        poll_interval_seconds=0.02,
    )

    with TestClient(app) as client:
        assert app.state.runner.is_running is False
        assert _runner_threads() == []
        health = client.get("/documents/healthz")
        assert health.status_code == 200
        assert health.json() == {"status": "ok", "readiness": expected_readiness}

        resp = client.post(
            INTAKE_URL,
            params={"source": "web", "external_id": CANARY_EXT_ID},
            content=CANARY_PDF,
            headers={"Content-Type": "application/pdf"},
        )
        assert resp.status_code == 503
        assert resp.json()["code"] == expected_readiness
        assert resp.headers.get("cache-control") == "no-store"

        time.sleep(0.1)
        assert ocr_calls == 0
        if pre_doc_id is not None:
            job = app.state.store.get_job(pre_doc_id)
            assert job is not None and job.state == "pending" and job.attempts == 0

    service_log = log_dir() / "documents.log"
    messages = (
        service_log.read_text(encoding="utf-8")
        if service_log.exists()
        else "\n".join(rec.getMessage() for rec in caplog.records)
    )
    assert f"documents: runner_disabled readiness={expected_readiness}" in messages
    _assert_no_canaries(caplog=caplog, db_path=db_path)


def test_after_operator_ack_normal_service_restart_starts_runner_and_processes_intake(
    tmp_path: Path,
):
    db_path = tmp_path / "ack-restart.db"
    seed = b"s2e-ack-restart-seed"
    adapter = InMemoryKeyAdapter.from_seed(seed)

    # First boot: pre-acknowledgement -> setup_required, no runner, intake 503.
    app_before_ack = docs_app.create_app(
        key_adapter=adapter,
        db_path=db_path,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_TEXT}),
        poll_interval_seconds=60.0,
    )
    with TestClient(app_before_ack) as client:
        assert app_before_ack.state.runner.is_running is False
        assert _runner_threads() == []
        assert (
            client.post(
                INTAKE_URL,
                params={"source": "web"},
                content=CANARY_PDF,
                headers={"Content-Type": "application/pdf"},
            ).status_code
            == 503
        )
        # Operator runs `bin/nm documents-key acknowledge-recovery`.
        app_before_ack.state.store.acknowledge_recovery()
        # Runner still does not start until normal service restart.
        assert app_before_ack.state.runner.is_running is False
        assert _runner_threads() == []

    # Normal service restart after ack: runner starts and processes new intake immediately.
    app_after_restart = docs_app.create_app(
        key_adapter=InMemoryKeyAdapter.from_seed(seed),
        db_path=db_path,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_TEXT}),
        poll_interval_seconds=60.0,
    )
    with TestClient(app_after_restart) as client:
        assert app_after_restart.state.runner.is_running is True
        assert len(_runner_threads()) == 1
        assert client.get("/documents/healthz").json() == {
            "status": "ok",
            "readiness": "ready",
        }
        resp = client.post(
            INTAKE_URL,
            params={"source": "web", "external_id": "after-restart-1"},
            content=CANARY_PDF,
            headers={"Content-Type": "application/pdf"},
        )
        assert resp.status_code == 202
        doc_id = resp.json()["id"]
        assert _wait_until(
            lambda: (
                (s := app_after_restart.state.store.get_summary(doc_id)) is not None
                and s.state == "ready"
            ),
            timeout=2.0,
        )
    assert _runner_threads() == []


def test_locked_key_restart_after_unlock_starts_runner_and_recovers_orphaned_job(
    tmp_path: Path,
):
    seed = b"s2e-unlock-restart-seed"
    store, _, db_path = _make_ready_store(tmp_path, seed=seed)
    orphan = store.ingest(CANARY_PDF, mime="application/pdf", source_kind="web")
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "UPDATE document_jobs SET state = 'running', attempts = 1, started_at = '2026-01-01T00:00:00Z' "
            "WHERE document_id = ?",
            (orphan.id,),
        )
        conn.commit()

    # Boot while Keychain is locked: no runner starts, orphaned job untouched, intake 503.
    locked_app = docs_app.create_app(
        key_adapter=InMemoryKeyAdapter.unavailable("keychain_locked"),
        db_path=db_path,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_TEXT}),
        poll_interval_seconds=0.05,
    )
    with TestClient(locked_app) as client:
        assert locked_app.state.runner.is_running is False
        assert _runner_threads() == []
        assert client.get("/documents/healthz").json() == {
            "status": "ok",
            "readiness": "key_unavailable",
        }
        assert (
            client.post(
                INTAKE_URL,
                params={"source": "web"},
                content=CANARY_PDF,
                headers={"Content-Type": "application/pdf"},
            ).status_code
            == 503
        )
        time.sleep(0.08)
        job_locked = store.get_job(orphan.id)
        assert job_locked is not None and job_locked.state == "running"

    # Unlock + normal service restart: runner starts, recovers orphaned job, processes to ready.
    unlocked_app = docs_app.create_app(
        key_adapter=InMemoryKeyAdapter.from_seed(seed),
        db_path=db_path,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_TEXT}),
        poll_interval_seconds=60.0,
    )
    with TestClient(unlocked_app):
        assert unlocked_app.state.runner.is_running is True
        assert _wait_until(
            lambda: (
                (s := store.get_summary(orphan.id)) is not None and s.state == "ready"
            ),
            timeout=5.0,
        )
        done_job = store.get_job(orphan.id)
        assert (
            done_job is not None and done_job.state == "done" and done_job.attempts == 2
        )
    assert _runner_threads() == []


# ---------------------------------------------------------------------------
# 11. Event-loop responsiveness: event loop never runs blocking OCR/crypto/SQLite
# ---------------------------------------------------------------------------


def test_event_loop_remains_responsive_during_blocking_ocr_and_never_runs_blocking_work(
    tmp_path: Path,
):
    _, adapter, db_path = _make_ready_store(tmp_path)
    blocking = _BlockingCancelableOCRBackend()
    app = docs_app.create_app(
        key_adapter=adapter,
        db_path=db_path,
        ocr_backend=blocking,
        poll_interval_seconds=60.0,
    )

    async def run() -> None:
        loop_tid = threading.get_ident()
        observed_tids: dict[str, list[int]] = {
            "initialize": [],
            "readiness": [],
            "ingest": [],
            "claim": [],
            "stop": [],
        }

        real_init = app.state.store.initialize
        real_readiness = app.state.store.readiness
        real_ingest = app.state.store.ingest
        real_claim = app.state.store.claim_next_job
        real_stop = app.state.runner.stop

        def wrap(key: str, fn: Callable[..., Any]) -> Callable[..., Any]:
            def inner(*args: Any, **kwargs: Any) -> Any:
                observed_tids[key].append(threading.get_ident())
                return fn(*args, **kwargs)

            return inner

        app.state.store.initialize = wrap("initialize", real_init)  # type: ignore[method-assign]
        app.state.store.readiness = wrap("readiness", real_readiness)  # type: ignore[method-assign]
        app.state.store.ingest = wrap("ingest", real_ingest)  # type: ignore[method-assign]
        app.state.store.claim_next_job = wrap("claim", real_claim)  # type: ignore[method-assign]
        app.state.runner.stop = wrap("stop", real_stop)  # type: ignore[method-assign]

        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client,
        ):
            r1 = await client.post(
                f"{INTAKE_URL}?source=web&external_id=loop-1",
                content=CANARY_PDF,
                headers={"Content-Type": "application/pdf"},
            )
            assert r1.status_code == 202
            assert await asyncio.to_thread(blocking.entered.wait, 5.0)

            # While OCR is actively blocked on the runner thread, healthz and a second
            # intake POST both complete swiftly without event-loop stalls.
            t0 = time.monotonic()
            health_resp = await asyncio.wait_for(
                client.get("/documents/healthz"), timeout=1.0
            )
            r2 = await asyncio.wait_for(
                client.post(
                    f"{INTAKE_URL}?source=web&external_id=loop-2",
                    content=CANARY_PDF,
                    headers={"Content-Type": "application/pdf"},
                ),
                timeout=1.0,
            )
            assert time.monotonic() - t0 < 1.0
            assert health_resp.status_code == 200
            assert health_resp.json() == {"status": "ok", "readiness": "ready"}
            assert r2.status_code == 202

        # Lifespan exit cancelled & joined via asyncio.to_thread (not on event loop).
        for phase, tids in observed_tids.items():
            assert tids, f"expected calls recorded for {phase}"
            assert all(tid != loop_tid for tid in tids), (
                f"{phase} ran on event loop thread"
            )
        assert blocking.ocr_thread_ids
        assert all(tid != loop_tid for tid in blocking.ocr_thread_ids)

    asyncio.run(run())
    assert _runner_threads() == []


# ---------------------------------------------------------------------------
# 12. Repeated start/stop idempotence, parameter validation & Linux import seam
# ---------------------------------------------------------------------------


def test_runner_repeated_start_stop_idempotence_and_validation(tmp_path: Path):
    store, _, _ = _make_ready_store(tmp_path)
    blocking = _BlockingCancelableOCRBackend()
    processor = DocumentProcessor(store, ocr_backend=blocking)

    # Validation rejects non-positive, boolean, non-finite, or over-cap intervals.
    for bad_val in (0, 0.0, -1.0, True, False, float("nan"), float("inf"), 301.0, "1"):
        with pytest.raises(ValueError):
            ProcessingRunner(processor, poll_interval_seconds=bad_val)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            ProcessingRunner(processor, error_backoff_seconds=bad_val)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            ProcessingRunner(processor, stop_timeout_seconds=bad_val)  # type: ignore[arg-type]

    assert DEFAULT_POLL_INTERVAL_SECONDS > 0
    assert DEFAULT_ERROR_BACKOFF_SECONDS > 0
    assert DEFAULT_STOP_TIMEOUT_SECONDS > 0

    runner = ProcessingRunner(processor, poll_interval_seconds=60.0)
    for bad_val in (0, 0.0, -1.0, True, False, float("nan"), float("inf"), 301.0, "1"):
        with pytest.raises(ValueError):
            runner.stop(timeout_seconds=bad_val)  # type: ignore[arg-type]

    # Stopping before starting is an idempotent no-op.
    runner.stop()
    runner.stop()
    assert runner.is_running is False

    # Repeated start() returns True once, then False, with only one daemon thread.
    assert runner.start() is True
    assert runner.start() is False
    assert runner.is_running is True
    assert len(_runner_threads()) == 1
    assert _non_daemon_runner_threads() == []

    # Concurrent start() from multiple threads never creates more than one runner thread.
    start_results: list[bool] = []
    racer_errors: list[BaseException] = []
    start_lock = threading.Lock()
    barrier = threading.Barrier(4, timeout=5.0)

    def _race_start() -> None:
        try:
            barrier.wait(timeout=5.0)
            res = runner.start()
            with start_lock:
                start_results.append(res)
        except BaseException as exc:  # noqa: BLE001 - capture any barrier/start failure
            with start_lock:
                racer_errors.append(exc)

    racers = [threading.Thread(target=_race_start) for _ in range(4)]
    try:
        for th in racers:
            th.start()
        for th in racers:
            th.join(timeout=5.0)
            assert not th.is_alive()
    finally:
        barrier.abort()
        for th in racers:
            if th.is_alive():
                th.join(timeout=5.0)
            assert not th.is_alive()
    assert racer_errors == []
    assert start_results == [False, False, False, False]
    assert len(_runner_threads()) == 1

    # Cycle 1: ingest doc 1, cancel mid-OCR via stop(), stop() again idempotently.
    doc1 = store.ingest(CANARY_PDF, mime="application/pdf", source_kind="web")
    runner.wake()
    assert blocking.entered.wait(timeout=5.0)
    runner.stop()
    runner.stop()
    assert runner.is_running is False
    assert _runner_threads() == []
    j1 = store.get_job(doc1.id)
    assert j1 is not None and j1.state == "pending" and j1.attempts == 0

    # Cycle 2: start() again resets cancellation and processes doc 1 + doc 2 to completion.
    blocking.release.set()
    assert runner.start() is True
    assert runner.start() is False
    doc2 = store.ingest(CANARY_PDF, mime="application/pdf", source_kind="web")
    runner.wake()
    assert _wait_until(
        lambda: (
            (s1 := store.get_summary(doc1.id)) is not None
            and s1.state == "ready"
            and (s2 := store.get_summary(doc2.id)) is not None
            and s2.state == "ready"
        ),
        timeout=5.0,
    )
    runner.stop()
    runner.stop()
    assert runner.is_running is False
    assert _runner_threads() == []


def test_app_lifespan_repeated_start_stop_cycles_are_clean_and_idempotent(
    tmp_path: Path,
):
    store, adapter, db_path = _make_ready_store(tmp_path)
    app = docs_app.create_app(
        key_adapter=adapter,
        db_path=db_path,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_TEXT}),
        poll_interval_seconds=60.0,
    )

    async def run() -> None:
        for idx in range(3):
            async with (
                app.router.lifespan_context(app),
                httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app=app),
                    base_url="http://testserver",
                ) as client,
            ):
                assert app.state.runner.is_running is True
                assert len(_runner_threads()) == 1
                resp = await client.post(
                    f"{INTAKE_URL}?source=web&external_id=cycle-{idx}",
                    content=CANARY_PDF,
                    headers={"Content-Type": "application/pdf"},
                )
                assert resp.status_code == 202
                doc_id = resp.json()["id"]
                assert await asyncio.to_thread(
                    _wait_until,
                    lambda did=doc_id: (
                        (s := store.get_summary(did)) is not None and s.state == "ready"
                    ),
                    timeout=2.0,
                )
            assert app.state.runner.is_running is False
            assert _runner_threads() == []

    asyncio.run(run())


def _assert_claim_restored(
    store: DocumentStore, doc_id: str, summary_orig: Any
) -> None:
    job = store.get_job(doc_id)
    assert job is not None
    assert job.state == "pending"
    assert job.attempts == 0
    assert job.started_at is None
    assert store.get_summary(doc_id) == summary_orig


def test_processor_cancellation_at_every_stage_restores_claim_without_failure(
    tmp_path: Path,
):
    store, _, _ = _make_ready_store(tmp_path)
    doc = store.ingest(CANARY_PDF, mime="application/pdf", source_kind="web")
    summary_orig = store.get_summary(doc.id)

    # 1. Cancelled before claim_next_job: never claims, raises ProcessingCancelledError.
    proc_pre = DocumentProcessor(
        store, ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_TEXT})
    )
    proc_pre.cancel()
    with pytest.raises(ProcessingCancelledError):
        proc_pre.run_one()
    _assert_claim_restored(store, doc.id, summary_orig)

    # 2. Cancelled right after claim_next_job (before open_document).
    proc_post_claim = DocumentProcessor(
        store, ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_TEXT})
    )
    real_claim = store.claim_next_job

    def cancel_after_claim():
        claimed = real_claim()
        if claimed is not None:
            proc_post_claim.cancel()
        return claimed

    store.claim_next_job = cancel_after_claim  # type: ignore[method-assign]
    try:
        with pytest.raises(ProcessingCancelledError):
            proc_post_claim.run_one()
    finally:
        store.claim_next_job = real_claim  # type: ignore[method-assign]
    _assert_claim_restored(store, doc.id, summary_orig)

    # 3. Cancelled after OCR returns, right before classify/publish.
    proc_post_ocr: DocumentProcessor

    class CancelDuringOCR:
        def recognize(self, data: bytes, mime: str, **_kwargs: Any) -> OCRResult:
            proc_post_ocr.cancel()
            return _ocr_result(PASSPORT_TEXT, mime=mime)

    proc_post_ocr = DocumentProcessor(store, ocr_backend=CancelDuringOCR())
    with pytest.raises(ProcessingCancelledError):
        proc_post_ocr.run_one()
    _assert_claim_restored(store, doc.id, summary_orig)

    # 4. Cancelled during OCR when backend raises OCRError due to cancel:
    #    must still map to ProcessingCancelledError and restore claim (never fail_job!).
    proc_err_on_cancel: DocumentProcessor

    class ErrorOnCancelOCR:
        def recognize(self, data: bytes, mime: str, **_kwargs: Any) -> OCRResult:
            proc_err_on_cancel.cancel()
            raise OCRError("ocr_worker_failed")

    proc_err_on_cancel = DocumentProcessor(store, ocr_backend=ErrorOnCancelOCR())
    with pytest.raises(ProcessingCancelledError) as exc_info:
        proc_err_on_cancel.run_one()
    assert exc_info.value.__cause__ is None and exc_info.value.__context__ is None
    _assert_claim_restored(store, doc.id, summary_orig)

    # 5. Cancelled inside classifier (before publish): claim restored, no content write.
    proc_in_classify: DocumentProcessor

    def cancel_in_classifier(pages: Any, *, locale: str = "en-CA"):
        proc_in_classify.cancel()
        raise RuntimeError(f"cancelled mid-classify {CANARY_EXC}")

    proc_in_classify = DocumentProcessor(
        store,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_TEXT}),
        classifier=cancel_in_classifier,  # type: ignore[arg-type]
    )
    with pytest.raises(ProcessingCancelledError):
        proc_in_classify.run_one()
    _assert_claim_restored(store, doc.id, summary_orig)


def _all_log_text(caplog: pytest.LogCaptureFixture) -> str:
    parts = [rec.getMessage() for rec in caplog.records]
    service_log = log_dir() / "documents.log"
    if service_log.exists():
        parts.append(service_log.read_text(encoding="utf-8"))
    return "\n".join(parts)


def test_processor_cancel_wins_before_final_publish_with_barrier(tmp_path: Path):
    # Deterministic cancel wins: cancel completes before publish starts;
    # claim is restored to pending with attempt 0 and document remains untouched.
    store, _, _ = _make_ready_store(tmp_path, db_name="lin-cancel-wins.db")
    doc = store.ingest(CANARY_PDF, mime="application/pdf", source_kind="web")
    summary_orig = store.get_summary(doc.id)

    in_classifier = threading.Event()
    release_classifier = threading.Event()

    def gated_classifier(pages: Any, *, locale: str = "en-CA"):
        in_classifier.set()
        assert release_classifier.wait(timeout=5.0)
        return classify_pages(pages, locale=locale)

    proc = DocumentProcessor(
        store,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_TEXT}),
        classifier=gated_classifier,
    )
    runner = ProcessingRunner(proc, poll_interval_seconds=60.0)
    stop_errors: list[BaseException] = []

    def _stop() -> None:
        try:
            runner.stop(timeout_seconds=5.0)
        except BaseException as exc:  # noqa: BLE001
            stop_errors.append(exc)

    stop_th = threading.Thread(target=_stop)
    runner.start()
    try:
        assert in_classifier.wait(timeout=5.0)
        stop_th.start()
        assert _wait_until(lambda: proc.is_cancelled, timeout=5.0)
        release_classifier.set()
        stop_th.join(timeout=5.0)
        assert not stop_th.is_alive()
    finally:
        release_classifier.set()
        if stop_th.is_alive():
            stop_th.join(timeout=5.0)
        assert not stop_th.is_alive()
        runner.stop(timeout_seconds=5.0)

    assert stop_errors == []
    _assert_claim_restored(store, doc.id, summary_orig)
    assert _runner_threads() == []


def test_processor_publish_wins_and_linearizes_cancel_behind_shared_lock(
    tmp_path: Path,
):
    # Deterministic publish wins: publish enters complete_job under the shared
    # linearization lock before cancel arrives; cancel waits until publish commits,
    # shutdown treats doc1 as complete, and doc2 stays untouched pending.
    db_path = tmp_path / "lin-publish-wins.db"
    adapter = InMemoryKeyAdapter.from_seed(b"s2e-lin-publish-wins")
    entered_publish = threading.Event()
    release_publish = threading.Event()

    class BarrierPublishStore(DocumentStore):
        def complete_job(self, *args: Any, **kwargs: Any):
            entered_publish.set()
            assert release_publish.wait(timeout=5.0)
            return super().complete_job(*args, **kwargs)

    store = BarrierPublishStore(key_adapter=adapter, db_path=db_path)
    store.initialize()
    store.acknowledge_recovery()
    doc1 = store.ingest(CANARY_PDF, mime="application/pdf", source_kind="web")
    doc2 = store.ingest(CANARY_PDF, mime="application/pdf", source_kind="web")

    proc = DocumentProcessor(
        store,
        ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_TEXT}),
    )
    runner = ProcessingRunner(proc, poll_interval_seconds=60.0)
    stop_errors: list[BaseException] = []

    def _stop() -> None:
        try:
            runner.stop(timeout_seconds=5.0)
        except BaseException as exc:  # noqa: BLE001
            stop_errors.append(exc)

    stop_th = threading.Thread(target=_stop)
    runner.start()
    try:
        assert entered_publish.wait(timeout=5.0)
        stop_th.start()
        # Cancel must wait for the in-flight publish holding the shared lock.
        time.sleep(0.05)
        assert stop_th.is_alive()
        assert proc.is_cancelled is False
        release_publish.set()
        stop_th.join(timeout=5.0)
        assert not stop_th.is_alive()
    finally:
        release_publish.set()
        if stop_th.is_alive():
            stop_th.join(timeout=5.0)
        assert not stop_th.is_alive()
        runner.stop(timeout_seconds=5.0)

    assert stop_errors == []
    _assert_doc_job_state(
        store,
        doc1.id,
        doc_state="ready",
        job_state="done",
        attempts=1,
        error_code=None,
        version=2,
    )
    _assert_doc_job_state(
        store,
        doc2.id,
        doc_state="processing",
        job_state="pending",
        attempts=0,
        error_code=None,
        version=1,
    )
    assert _runner_threads() == []


def _assert_linearized_cancel_or_publish(store: DocumentStore, doc_id: str) -> None:
    summary = store.get_summary(doc_id)
    job = store.get_job(doc_id)
    assert summary is not None and job is not None
    assert job.started_at is None
    assert summary.last_error_code is None
    state_tuple = (job.state, job.attempts, summary.state, summary.version)
    assert state_tuple in (
        ("pending", 0, "processing", 1),
        ("done", 1, "ready", 2),
    )


def test_processor_cancel_vs_publish_simultaneous_barrier_race_is_linearizable(
    tmp_path: Path,
):
    # Simultaneous barrier race at the classifier->publish boundary:
    # every iteration lands cleanly in either cancel-won or publish-won, never split.
    for idx in range(6):
        store, _, _ = _make_ready_store(tmp_path, db_name=f"lin-race-{idx}.db")
        doc1 = store.ingest(CANARY_PDF, mime="application/pdf", source_kind="web")
        doc2 = store.ingest(CANARY_PDF, mime="application/pdf", source_kind="web")
        race_barrier = threading.Barrier(2, timeout=5.0)
        race_errors: list[BaseException] = []

        def _racy_classifier(
            pages: Any,
            *,
            locale: str = "en-CA",
            b: threading.Barrier = race_barrier,
        ):
            b.wait(timeout=5.0)
            return classify_pages(pages, locale=locale)

        proc = DocumentProcessor(
            store,
            ocr_backend=FakeOCRBackend({"application/pdf": PASSPORT_TEXT}),
            classifier=_racy_classifier,
        )
        runner = ProcessingRunner(proc, poll_interval_seconds=60.0)

        def _racy_stop(
            b: threading.Barrier = race_barrier,
            r: ProcessingRunner = runner,
            errs: list[BaseException] = race_errors,
        ) -> None:
            try:
                b.wait(timeout=5.0)
                r.stop(timeout_seconds=5.0)
            except BaseException as exc:  # noqa: BLE001
                errs.append(exc)

        stop_th = threading.Thread(target=_racy_stop)
        runner.start()
        try:
            stop_th.start()
            stop_th.join(timeout=5.0)
            assert not stop_th.is_alive()
        finally:
            race_barrier.abort()
            if stop_th.is_alive():
                stop_th.join(timeout=5.0)
            assert not stop_th.is_alive()
            runner.stop(timeout_seconds=5.0)

        assert race_errors == []
        _assert_linearized_cancel_or_publish(store, doc1.id)
        _assert_doc_job_state(
            store,
            doc2.id,
            doc_state="processing",
            job_state="pending",
            attempts=0,
            error_code=None,
            version=1,
        )
        assert _runner_threads() == []


def test_runner_and_app_reject_incompatible_unbounded_ocr_backends_at_startup(
    tmp_path: Path,
):
    store, adapter, db_path = _make_ready_store(tmp_path)

    # All built-in backends conform to CancellableOCRBackend.
    for builtin in (
        FakeOCRBackend(),
        UnsupportedPlatformOCRBackend(),
        SubprocessOCRBackend(),
    ):
        assert isinstance(builtin, CancellableOCRBackend)
        assert is_cancellable_ocr_backend(builtin)

    class MissingCancelOCR:
        def recognize(self, data: bytes, mime: str, **_kwargs: Any) -> OCRResult:
            return _ocr_result(PASSPORT_TEXT, mime=mime)

    class MissingResetOCR:
        def recognize(self, data: bytes, mime: str, **_kwargs: Any) -> OCRResult:
            return _ocr_result(PASSPORT_TEXT, mime=mime)

        def cancel(self) -> None:
            return None

    class BadCancelSigOCR:
        def recognize(self, data: bytes, mime: str, **_kwargs: Any) -> OCRResult:
            return _ocr_result(PASSPORT_TEXT, mime=mime)

        def cancel(self, required_arg: str) -> None:
            _ = required_arg

        def reset_cancel(self) -> None:
            return None

    for bad in (MissingCancelOCR(), MissingResetOCR(), BadCancelSigOCR()):
        assert not is_cancellable_ocr_backend(bad)
        proc = DocumentProcessor(store, ocr_backend=bad)  # type: ignore[arg-type]
        assert proc.supports_cancellation is False
        with pytest.raises(TypeError, match="CancellableOCRBackend"):
            ProcessingRunner(proc)
        with pytest.raises(TypeError, match="CancellableOCRBackend"):
            docs_app.create_app(
                key_adapter=adapter,
                db_path=db_path,
                ocr_backend=bad,  # type: ignore[arg-type]
            )
    assert _runner_threads() == []


def test_runner_stop_deadline_is_a_bounded_lifespan_failure(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(logging.DEBUG)

    class _DelayedCancelOCR:
        """Cancellable backend that deliberately delays unwinding past stop deadline."""

        def __init__(self) -> None:
            self.entered = threading.Event()
            self.cancel_called = threading.Event()
            self.release_after_deadline = threading.Event()

        def cancel(self) -> None:
            self.cancel_called.set()

        def reset_cancel(self) -> None:
            self.cancel_called.clear()

        def recognize(self, data: bytes, mime: str, **_kwargs: Any) -> OCRResult:
            self.entered.set()
            assert self.release_after_deadline.wait(timeout=5.0)
            raise ProcessingCancelledError()

    # 1. Direct ProcessingRunner.stop(timeout_seconds=...) deadline path.
    store1, _, _ = _make_ready_store(tmp_path, db_name="deadline-direct.db")
    doc1 = store1.ingest(CANARY_PDF, mime="application/pdf", source_kind="web")
    delayed1 = _DelayedCancelOCR()
    runner1 = ProcessingRunner(
        DocumentProcessor(store1, ocr_backend=delayed1),
        poll_interval_seconds=60.0,
        stop_timeout_seconds=0.1,
    )
    runner1.start()
    try:
        assert delayed1.entered.wait(timeout=5.0)
        t0 = time.monotonic()
        with pytest.raises(TimeoutError):
            runner1.stop(timeout_seconds=0.1)
        elapsed = time.monotonic() - t0
        assert 0.08 <= elapsed < 1.0
        assert delayed1.cancel_called.is_set()
        assert runner1.is_running is True
        assert _non_daemon_runner_threads() == []
        # Cannot spawn a second thread while the timed-out stop is still winding down.
        with pytest.raises(RuntimeError, match="still stopping"):
            runner1.start()
    finally:
        delayed1.release_after_deadline.set()
        runner1.stop(timeout_seconds=5.0)

    assert runner1.is_running is False
    assert _runner_threads() == []
    assert _non_daemon_runner_threads() == []
    j1 = store1.get_job(doc1.id)
    assert j1 is not None and j1.state == "pending" and j1.attempts == 0

    # 2. FastAPI lifespan shutdown with short stop_timeout_seconds never hangs event loop.
    _store2, adapter2, db2 = _make_ready_store(tmp_path, db_name="deadline-app.db")
    delayed2 = _DelayedCancelOCR()
    app = docs_app.create_app(
        key_adapter=adapter2,
        db_path=db2,
        ocr_backend=delayed2,
        poll_interval_seconds=60.0,
        stop_timeout_seconds=0.1,
    )

    async def run_lifespan_deadline() -> tuple[float, int]:
        ticks = 0
        stop_heartbeat = asyncio.Event()

        async def heartbeat() -> None:
            nonlocal ticks
            while not stop_heartbeat.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        hb_task = asyncio.create_task(heartbeat())
        try:
            with pytest.raises(TimeoutError) as failure:
                async with (
                    httpx2.AsyncClient(
                        transport=httpx2.ASGITransport(app=app),
                        base_url="http://testserver",
                    ) as client,
                    app.router.lifespan_context(app),
                ):
                    resp = await client.post(
                        f"{INTAKE_URL}?source=web&external_id={CANARY_EXT_ID}",
                        content=CANARY_PDF,
                        headers={"Content-Type": "application/pdf"},
                    )
                    assert resp.status_code == 202
                    assert await asyncio.to_thread(delayed2.entered.wait, 5.0)
                    ticks_before_exit = ticks
                    exit_started = time.monotonic()
            exit_elapsed = time.monotonic() - exit_started
            assert (
                str(failure.value)
                == "documents processing runner did not stop before deadline"
            )
            ticks_during_exit = ticks - ticks_before_exit
            return exit_elapsed, ticks_during_exit
        finally:
            stop_heartbeat.set()
            await asyncio.wait_for(hb_task, timeout=2.0)

    try:
        exit_elapsed, ticks_during_exit = asyncio.run(run_lifespan_deadline())
        assert 0.08 <= exit_elapsed < 1.0
        assert ticks_during_exit >= 2
        assert delayed2.cancel_called.is_set()
        assert app.state.runner.is_running
        assert len(_runner_threads()) == 1
        assert _non_daemon_runner_threads() == []
    finally:
        # Test cleanup only, after checking that lifespan failed with a survivor.
        delayed2.release_after_deadline.set()
        app.state.runner.stop(timeout_seconds=5.0)

    assert app.state.runner.is_running is False
    assert _runner_threads() == []
    assert _non_daemon_runner_threads() == []
    records = map(json.loads, (log_dir() / "documents.log").read_text().splitlines())
    assert [rec["message"] for rec in records if rec["level"] == "ERROR"] == [
        "documents: runner_stop_timeout phase=join"
    ]
    _assert_no_canaries(caplog=caplog, db_path=db2)


async def _host_with_stuck_ocr(tmp_path: Path) -> None:
    # Use Uvicorn's actual ASGI lifespan driver without opening a listening socket.
    from uvicorn import Config
    from uvicorn.lifespan.on import LifespanOn

    store, adapter, db_path = _make_ready_store(tmp_path)
    store.ingest(CANARY_PDF, mime="application/pdf", source_kind="web")
    ready = tmp_path / "ocr.ready"
    owned_backend = _make_scratch_subprocess_backend(
        tmp_path,
        mode="block_with_descendants",
        spec={
            "pid_file": str(tmp_path / "worker.pid"),
            "grandchild_pid_file": str(tmp_path / "child.pid"),
            "great_grandchild_pid_file": str(tmp_path / "grandchild.pid"),
            "ready_file": str(ready),
        },
    )
    stalled = threading.Event()

    class StuckAfterCancelOCR:
        cancel = owned_backend.cancel
        reset_cancel = owned_backend.reset_cancel

        def recognize(self, data: bytes, mime: str, **kwargs: Any) -> OCRResult:
            try:
                return owned_backend.recognize(data, mime, **kwargs)
            finally:
                # Owned subprocess cleanup has run; this Python call still won't return.
                stalled.set()
                time.sleep(30.0)

    app = docs_app.create_app(
        key_adapter=adapter,
        db_path=db_path,
        ocr_backend=StuckAfterCancelOCR(),
        stop_timeout_seconds=1.0,
    )
    config = Config(app, lifespan="on", log_level="info")
    config.load()
    lifespan = LifespanOn(config)
    await lifespan.startup()
    assert not lifespan.startup_failed
    assert await asyncio.to_thread(_wait_until, ready.exists, timeout=5.0)
    await lifespan.shutdown()
    assert lifespan.shutdown_failed, "uvicorn received a successful shutdown"
    assert stalled.is_set()
    assert len(_runner_threads()) == 1
    assert _non_daemon_runner_threads() == []
    # No escape hatch or manual release: return normally to interpreter shutdown.


def test_uvicorn_lifespan_failure_does_not_keep_host_or_ocr_descendants_alive(
    tmp_path: Path,
):
    worker_pid = tmp_path / "worker.pid"
    try:
        host = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import asyncio, runpy, sys; from pathlib import Path; "
                    "run = runpy.run_path(sys.argv[1])['_host_with_stuck_ocr']; "
                    "asyncio.run(run(Path(sys.argv[2])))"
                ),
                str(Path(__file__).resolve()),
                str(tmp_path),
            ],
            capture_output=True,
            timeout=10.0,
            check=False,
        )
        assert host.returncode == 0, host.stderr.decode()
        assert b"Application shutdown failed" in host.stderr
        assert (
            b"TimeoutError: documents processing runner did not stop before deadline"
            in host.stderr
        )
        _assert_blob_clean(host.stdout + host.stderr, ALL_CANARIES)
        for path in (worker_pid, tmp_path / "child.pid", tmp_path / "grandchild.pid"):
            assert _wait_pid_dead(int(path.read_text()), timeout=2.0)
    except BaseException:
        # If shutdown regresses, don't leave the scratch OCR group running.
        if worker_pid.exists():
            with suppress(ProcessLookupError):
                os.killpg(int(worker_pid.read_text()), signal.SIGKILL)
        raise


def test_runner_stop_from_inside_runner_thread_refuses_self_join(tmp_path: Path):
    store, _, _ = _make_ready_store(tmp_path)
    store.ingest(CANARY_PDF, mime="application/pdf", source_kind="web")
    self_stop_error: list[BaseException] = []
    done = threading.Event()
    runner_ref: list[ProcessingRunner] = []

    class SelfStoppingOCR(_CancellableTestOCR):
        def recognize(self, data: bytes, mime: str, **_kwargs: Any) -> OCRResult:
            try:
                runner_ref[0].stop()
            except BaseException as exc:  # noqa: BLE001
                self_stop_error.append(exc)
            finally:
                done.set()
            return _ocr_result(PASSPORT_TEXT, mime=mime)

    processor = DocumentProcessor(store, ocr_backend=SelfStoppingOCR())
    runner = ProcessingRunner(processor, poll_interval_seconds=60.0)
    runner_ref.append(runner)
    runner.start()
    try:
        assert done.wait(timeout=5.0)
    finally:
        runner.stop()
    assert len(self_stop_error) == 1
    assert isinstance(self_stop_error[0], RuntimeError)


def test_linux_import_seam_with_runner_and_app_loads_no_macos_modules() -> None:
    script = """
import sys

class BlockMacOS:
    BLOCKED = {"objc", "Quartz", "Foundation", "Cocoa", "AppKit", "CoreText", "Vision"}
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".", 1)[0] in self.BLOCKED:
            raise ModuleNotFoundError(f"blocked on Linux: {fullname}")
        return None

sys.meta_path.insert(0, BlockMacOS())

import nm_svc_documents
import nm_svc_documents.app
import nm_svc_documents.runner
from nm_svc_documents import (
    CancellableOCRBackend,
    ProcessingCancelledError,
    ProcessingRunner,
    default_ocr_backend,
    is_cancellable_ocr_backend,
)

assert ProcessingCancelledError().code == "processing_cancelled"
linux_ocr = default_ocr_backend(platform="linux")
assert isinstance(linux_ocr, CancellableOCRBackend)
assert is_cancellable_ocr_backend(linux_ocr)
assert [m for m in sys.modules if m.split(".", 1)[0] in BlockMacOS.BLOCKED] == []
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert WIRE_SCHEMA_VERSION == 1
