"""In-process serial background processing runner for the documents service (NM-268 S2e).

Owns at most one non-daemon background worker thread per service process over
`DocumentProcessor`. On start, recovers crash-orphaned running jobs under the
DB-scoped cross-process worker lease, drains pending jobs one at a time, wakes
immediately on new successful intake without lost wakeups, sleeps boundedly
when idle (no busy loop), logs runner/adapter errors content-free while keeping
the loop alive, and performs race-safe, bounded cancellation + thread join on
shutdown.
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
    """Single in-process non-daemon background runner over `DocumentProcessor`."""

    def __init__(
        self,
        processor: DocumentProcessor,
        *,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        error_backoff_seconds: float = DEFAULT_ERROR_BACKOFF_SECONDS,
    ) -> None:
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
        """Start the single non-daemon worker thread if not already running.

        Idempotent: returns True when a new thread is started and False when
        already running.
        """
        with self._lifecycle_lock:
            if self._thread is not None:
                if self._thread.is_alive():
                    return False
                self._thread.join()
                self._thread = None
            with self._cond:
                self._stop_requested = False
            self._processor.reset_cancel()
            thread = threading.Thread(
                target=self._run_loop,
                name="documents-processing-runner",
                daemon=False,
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

    def stop(self) -> None:
        """Cancel in-flight processing, stop the loop, and join the worker thread.

        Idempotent and bounded: safe to call repeatedly or when never started.
        """
        with self._lifecycle_lock:
            thread = self._thread
            if thread is threading.current_thread():
                raise RuntimeError(
                    "ProcessingRunner.stop() cannot be called from the runner thread"
                )
            with self._cond:
                self._stop_requested = True
                self._cond.notify_all()
            self._processor.cancel()
            if thread is None:
                return
            thread.join()
            self._thread = None
            _LOG.info("documents: runner_stopped")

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

    def _ensure_recovered(self, seen_seq: int) -> bool | None:
        rec = self._recover_step()
        if rec == "recovered":
            return True
        if rec == "cancelled":
            return None
        if rec == "busy":
            self._wait_idle(seen_seq)
            return False
        self._wait_backoff()
        return False

    def _run_process_cycle(self, seen_seq: int) -> bool:
        step = self._process_step()
        if step == "cancelled":
            return False
        if step == "processed":
            return True
        if step == "error":
            self._wait_backoff()
            return True
        self._wait_idle(seen_seq)
        return True

    def _run_loop(self) -> None:
        recovered = False
        while True:
            seen_seq = self._snapshot_wake_seq()
            if seen_seq is None:
                return
            if not recovered:
                status = self._ensure_recovered(seen_seq)
                if status is None:
                    return
                if not status:
                    continue
                recovered = True
                if self._is_stopping():
                    return
            if not self._run_process_cycle(seen_seq):
                return
