"""In-process serial background processing runner for the documents service (NM-268 S2e).

Owns at most one daemon background worker thread per service process over
`DocumentProcessor` with a cooperative `CancellableOCRBackend`. On start,
recovers crash-orphaned running jobs under the DB-scoped cross-process worker
lease, drains pending jobs one at a time, wakes immediately on new successful
intake without lost wakeups, sleeps boundedly when idle (no busy loop), logs
runner/adapter errors content-free while keeping the loop alive, and performs
race-safe, explicit-deadline cancellation + thread join on shutdown without
ever leaving a non-daemon survivor.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from typing import Literal

from .errors import ProcessingCancelledError, VaultError
from .processor import DocumentProcessor

_LOG = logging.getLogger("nm_core.documents")

DEFAULT_POLL_INTERVAL_SECONDS = 5.0
MAX_POLL_INTERVAL_SECONDS = 300.0
DEFAULT_ERROR_BACKOFF_SECONDS = 1.0
MAX_ERROR_BACKOFF_SECONDS = 300.0
DEFAULT_STOP_TIMEOUT_SECONDS = 10.0
MAX_STOP_TIMEOUT_SECONDS = 300.0

_RecoveryStep = Literal["recovered", "busy", "cancelled", "error"]
_ProcessStep = Literal["processed", "idle", "cancelled", "error"]


def _validate_positive_seconds(value: float, *, name: str, maximum: float) -> float:
    if type(value) not in (int, float):
        raise ValueError(f"{name} must be a finite number in (0, {maximum}]")
    result = float(value)
    if not math.isfinite(result) or result <= 0.0 or result > maximum:
        raise ValueError(f"{name} must be a finite number in (0, {maximum}]")
    return result


class ProcessingRunner:
    """Single in-process daemon background runner over `DocumentProcessor`."""

    def __init__(
        self,
        processor: DocumentProcessor,
        *,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        error_backoff_seconds: float = DEFAULT_ERROR_BACKOFF_SECONDS,
        stop_timeout_seconds: float = DEFAULT_STOP_TIMEOUT_SECONDS,
    ) -> None:
        processor.require_cancellable_ocr()
        self._processor = processor
        self._poll_interval_seconds = _validate_positive_seconds(
            poll_interval_seconds,
            name="poll_interval_seconds",
            maximum=MAX_POLL_INTERVAL_SECONDS,
        )
        self._error_backoff_seconds = _validate_positive_seconds(
            error_backoff_seconds,
            name="error_backoff_seconds",
            maximum=MAX_ERROR_BACKOFF_SECONDS,
        )
        self._stop_timeout_seconds = _validate_positive_seconds(
            stop_timeout_seconds,
            name="stop_timeout_seconds",
            maximum=MAX_STOP_TIMEOUT_SECONDS,
        )
        self._lifecycle_lock = threading.Lock()
        self._cond = threading.Condition()
        self._stop_requested = False
        self._wake_seq = 0
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        """Return True iff the background worker thread is currently alive."""
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self) -> bool:
        """Start the single daemon worker thread if not already running.

        Idempotent: returns True when a new thread is started and False when
        already running. Refuses to start with an incompatible non-cancellable
        OCR backend or while a previous timed-out stop is still winding down.
        """
        self._processor.require_cancellable_ocr()
        with self._lifecycle_lock:
            if self._thread is not None:
                if self._thread.is_alive():
                    if self._is_stopping():
                        raise RuntimeError(
                            "ProcessingRunner previous worker thread is still stopping"
                        )
                    return False
                self._thread.join()
                self._thread = None
            with self._cond:
                self._stop_requested = False
            self._processor.reset_cancel()
            thread = threading.Thread(
                target=self._run_loop,
                name="documents-processing-runner",
                daemon=True,
            )
            thread.start()
            self._thread = thread
            _LOG.info("documents: runner_started")
            return True

    def wake(self) -> None:
        """Signal the runner that new pending work may be available."""
        with self._cond:
            self._wake_seq += 1
            self._cond.notify_all()

    def _stop_locked(self, *, deadline: float) -> None:
        thread = self._thread
        if thread is threading.current_thread():
            raise RuntimeError(
                "ProcessingRunner.stop() cannot be called from the runner thread"
            )
        with self._cond:
            self._stop_requested = True
            self._cond.notify_all()
        remaining = max(0.0, deadline - time.monotonic())
        self._processor.cancel(timeout_seconds=remaining)
        if thread is None:
            return
        remaining = max(0.0, deadline - time.monotonic())
        thread.join(timeout=remaining)
        if thread.is_alive():
            _LOG.error("documents: runner_stop_timeout phase=join")
            raise TimeoutError(
                "documents processing runner did not stop before deadline"
            )
        self._thread = None
        _LOG.info("documents: runner_stopped")

    def stop(self, *, timeout_seconds: float | None = None) -> None:
        """Cancel in-flight processing, stop the loop, and join within a deadline.

        Safe to call repeatedly or when never started. Cancellation hooks must
        return promptly. A deadline miss raises `TimeoutError` and is fatal to
        the service lifecycle: it does not stop arbitrary Python code. The
        daemon worker does not prevent the hosting process from exiting.
        """
        effective_timeout = (
            self._stop_timeout_seconds
            if timeout_seconds is None
            else _validate_positive_seconds(
                timeout_seconds,
                name="timeout_seconds",
                maximum=MAX_STOP_TIMEOUT_SECONDS,
            )
        )
        deadline = time.monotonic() + effective_timeout
        if self._thread is threading.current_thread():
            raise RuntimeError(
                "ProcessingRunner.stop() cannot be called from the runner thread"
            )
        remaining = max(0.0, deadline - time.monotonic())
        if not self._lifecycle_lock.acquire(timeout=remaining):
            _LOG.error("documents: runner_stop_timeout phase=lifecycle_lock")
            raise TimeoutError(
                "documents processing runner did not stop before deadline"
            )
        try:
            self._stop_locked(deadline=deadline)
        finally:
            self._lifecycle_lock.release()

    def _is_stopping(self) -> bool:
        with self._cond:
            return self._stop_requested

    def _snapshot_wake_seq(self) -> int | None:
        with self._cond:
            if self._stop_requested:
                return None
            return self._wake_seq

    def _wait_idle(self, seen_seq: int) -> None:
        deadline = time.monotonic() + self._poll_interval_seconds
        with self._cond:
            while not self._stop_requested and self._wake_seq == seen_seq:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    return
                self._cond.wait(timeout=remaining)

    def _wait_backoff(self) -> None:
        deadline = time.monotonic() + self._error_backoff_seconds
        with self._cond:
            while not self._stop_requested:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    return
                self._cond.wait(timeout=remaining)

    def _log_step_error(self, phase: str, exc: Exception) -> None:
        if isinstance(exc, VaultError):
            _LOG.warning(
                "documents: runner_%s_error code=%s",
                phase,
                exc.code,
            )
            return
        _LOG.error(
            "documents: runner_%s_error error_type=%s",
            phase,
            type(exc).__name__,
        )

    def _recover_step(self) -> _RecoveryStep:
        try:
            recovered = self._processor.try_recover_on_startup()
        except ProcessingCancelledError:
            return "cancelled"
        except Exception as exc:  # noqa: BLE001 - keep runner alive with fixed content-free logs
            if self._is_stopping():
                return "cancelled"
            self._log_step_error("recovery", exc)
            return "error"
        if recovered is None:
            return "busy"
        if recovered:
            _LOG.info(
                "documents: runner_startup_recovered count=%d",
                len(recovered),
            )
        return "recovered"

    def _process_step(self) -> _ProcessStep:
        try:
            outcome = self._processor.run_one()
        except ProcessingCancelledError:
            _LOG.info("documents: runner_job_cancelled")
            return "cancelled"
        except Exception as exc:  # noqa: BLE001 - keep runner alive with fixed content-free logs
            if self._is_stopping():
                return "cancelled"
            self._log_step_error("step", exc)
            return "error"
        return "processed" if outcome is not None else "idle"

    def _recovery_iteration(self, seen_seq: int) -> tuple[bool, bool]:
        rec = self._recover_step()
        if rec == "cancelled":
            return False, False
        if rec == "recovered":
            return not self._is_stopping(), True
        if rec == "busy":
            self._wait_idle(seen_seq)
        else:
            self._wait_backoff()
        return True, False

    def _process_iteration(self, seen_seq: int) -> tuple[bool, bool]:
        step = self._process_step()
        if step == "cancelled":
            return False, True
        if step == "processed":
            return True, True
        if step == "error":
            self._wait_backoff()
            # Re-run lease-guarded recovery on the next tick so a fail-closed
            # step error after claim cannot leave a running job wedged.
            return True, False
        self._wait_idle(seen_seq)
        return True, True

    def _run_loop(self) -> None:
        recovered = False
        while (seen_seq := self._snapshot_wake_seq()) is not None:
            keep_running, recovered = (
                self._process_iteration(seen_seq)
                if recovered
                else self._recovery_iteration(seen_seq)
            )
            if not keep_running:
                return
