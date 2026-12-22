"""Local OCR seam, Wire Contract v1 parent supervision, and Linux fake backend.

Production Darwin OCR runs one isolated child process per document
(`python -I -B -m nm_svc_documents.ocr_worker`) over strict Wire Contract v1:
bounded stdin/stdout/stderr (zero stderr bytes retained), new session with
pre-reap `waitid` so timeout/overflow/signal/malformed protocol kills the
process group (`SIGKILL`), drains pipes boundedly, and reaps zombies, strict
UTF-8/JSON/schema/type/range/consistency validation, and fixed content-free
`OCRError` codes with cleared `__cause__`/`__context__`.
"""

from __future__ import annotations

import inspect
import json
import math
import os
import resource
import selectors
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Literal, Protocol, TypeGuard, runtime_checkable

from .errors import OCR_CHILD_ERROR_CODES, OCRError, ProcessingCancelledError
from .store import ALLOWED_MIMES, MAX_DOCUMENT_BYTES

WIRE_SCHEMA_VERSION = 1
STRUCTURED_ERROR_EXIT_CODE = 2
WORKER_MODULE = "nm_svc_documents.ocr_worker"

MAX_OCR_BYTES = MAX_DOCUMENT_BYTES  # 25 MiB
MAX_OCR_PAGES = 100
MAX_IMAGE_DIM = 20_000
MAX_IMAGE_PIXELS = 100_000_000
MAX_RENDER_DIM = 2_400
MAX_OUTPUT_CHARS = 2_000_000
DEFAULT_TIMEOUT_SECONDS = 300.0
EMBEDDED_TEXT_MIN_CHARS = 32
RENDER_DPI = 150.0

MAX_STDOUT_BYTES = 20 * 1024 * 1024
MAX_STDERR_BYTES = 64 * 1024
MAX_REPORTED_RSS_MB = 16_384.0
MAX_ELAPSED_SLACK_MS = 60_000.0

_PIPE_CHUNK = 65_536
_DRAIN_GRACE_S = 0.5
_DRAIN_MAX_BYTES = 256 * 1024
_WAIT_GRACE_S = 2.0
_CHILD_BACKEND = "pyobjc"
_RESULT_BACKEND = "pyobjc-subprocess"
_REAL_POPEN = subprocess.Popen
_HAS_POSIX_WAITID = hasattr(os, "waitid") and hasattr(os, "killpg")

OCR_ALLOWED_MIMES: frozenset[str] = ALLOWED_MIMES
OCR_IMAGE_MIMES: frozenset[str] = OCR_ALLOWED_MIMES - {"application/pdf"}
PDF_PAGE_SOURCES: frozenset[str] = frozenset({"embedded", "vision"})
IMAGE_PAGE_SOURCES: frozenset[str] = frozenset({"vision"})

_SUCCESS_KEYS = frozenset(
    {
        "schema_version",
        "mime",
        "page_count",
        "pages",
        "text",
        "truncated",
        "elapsed_ms",
        "peak_rss_mb",
        "backend",
    }
)
_PAGE_KEYS = frozenset({"page_number", "source", "text", "confidence", "elapsed_ms"})
_ERROR_KEYS = frozenset({"schema_version", "error_code"})
_FAKE_PDF_TRIGGERS = (
    (b"%FAKE-LOCKED-PDF", "password_protected_pdf"),
    (b"%FAKE-OVER-PAGES", "page_limit_exceeded"),
)
_FAKE_IMG_TRIGGERS = (
    (b"%FAKE-IMAGE-DIMS", "image_dimensions_exceeded"),
    (b"%FAKE-CORRUPT-IMAGE", "corrupt_image"),
)

PageSource = Literal["embedded", "vision", "fake"]


@dataclass(frozen=True, slots=True)
class PageOCR:
    """Validated per-page OCR output; repr/str redact extracted text."""

    page_number: int
    source: PageSource
    text: str
    confidence: float
    elapsed_ms: float

    def __repr__(self) -> str:
        return (
            f"PageOCR(page_number={self.page_number}, source={self.source!r}, "
            f"text_chars={len(self.text)}, confidence={self.confidence})"
        )

    __str__ = __repr__


@dataclass(frozen=True, slots=True)
class OCRResult:
    """Validated document OCR output; repr/str redact extracted text."""

    mime: str
    page_count: int
    pages: tuple[PageOCR, ...]
    text: str
    truncated: bool
    elapsed_ms: float
    peak_rss_mb: float
    backend: str

    def __repr__(self) -> str:
        return (
            f"OCRResult(mime={self.mime!r}, page_count={self.page_count}, "
            f"pages={len(self.pages)}, text_chars={len(self.text)}, "
            f"truncated={self.truncated}, backend={self.backend!r})"
        )

    __str__ = __repr__


class OCRBackend(Protocol):
    """Internal OCR seam implemented by Darwin subprocess and deterministic fakes."""

    def recognize(
        self,
        data: bytes,
        mime: str,
        *,
        max_bytes: int = MAX_OCR_BYTES,
        max_pages: int = MAX_OCR_PAGES,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> OCRResult: ...


@runtime_checkable
class CancellableOCRBackend(OCRBackend, Protocol):
    """Cooperative OCR cancellation, not a guarantee of thread termination.

    Hooks must return promptly and ``cancel()`` must signal in-flight OCR to
    unwind. The runtime shape check cannot enforce that behavior.
    """

    def cancel(self) -> None: ...

    def reset_cancel(self) -> None: ...


def _accepts_no_args(fn: object) -> bool:
    if not callable(fn):
        return False
    try:
        inspect.signature(fn).bind()
    except TypeError, ValueError:
        return False
    return True


def is_cancellable_ocr_backend(backend: object) -> TypeGuard[CancellableOCRBackend]:
    """Return True iff `backend` implements recognize(), cancel(), and reset_cancel()."""
    return (
        callable(getattr(backend, "recognize", None))
        and _accepts_no_args(getattr(backend, "cancel", None))
        and _accepts_no_args(getattr(backend, "reset_cancel", None))
    )


def _current_peak_rss_mb() -> float:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(rss / ((1024.0 * 1024.0) if sys.platform == "darwin" else 1024.0), 2)


def _float_in_range(value: Any, lo: float, hi: float) -> float | None:
    if type(value) is int:
        return float(value) if lo <= value <= hi else None
    if type(value) is float and math.isfinite(value) and lo <= value <= hi:
        return value
    return None


def _is_valid_utf8_str(value: Any) -> bool:
    if type(value) is not str:
        return False
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return False
    return True


def validate_ocr_request(
    data: bytes | bytearray | memoryview,
    mime: str,
    *,
    max_bytes: int = MAX_OCR_BYTES,
    max_pages: int = MAX_OCR_PAGES,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> memoryview:
    """Validate OCR bounds, MIME allowlist, and input size before execution."""
    if type(max_bytes) is not int or not (1 <= max_bytes <= MAX_OCR_BYTES):
        raise ValueError(f"max_bytes must be an int in 1..{MAX_OCR_BYTES}")
    if type(max_pages) is not int or not (1 <= max_pages <= MAX_OCR_PAGES):
        raise ValueError(f"max_pages must be an int in 1..{MAX_OCR_PAGES}")
    timeout_val = _float_in_range(timeout_seconds, 0.0, DEFAULT_TIMEOUT_SECONDS)
    if timeout_val is None or timeout_val <= 0.0:
        raise ValueError(
            f"timeout_seconds must be a finite number in (0, {DEFAULT_TIMEOUT_SECONDS}]"
        )
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("data must be bytes-like")
    view = memoryview(data).cast("B")
    if len(view) > max_bytes:
        raise OCRError("file_too_large")
    if type(mime) is not str or mime not in OCR_ALLOWED_MIMES:
        raise OCRError("unsupported_mime")
    return view


def _validate_pipe_caps(max_stdout: int, max_stderr: int) -> None:
    if type(max_stdout) is not int or not (1 <= max_stdout <= MAX_STDOUT_BYTES):
        raise ValueError(f"max_stdout_bytes must be an int in 1..{MAX_STDOUT_BYTES}")
    if type(max_stderr) is not int or not (1 <= max_stderr <= MAX_STDERR_BYTES):
        raise ValueError(f"max_stderr_bytes must be an int in 1..{MAX_STDERR_BYTES}")


def _reject_nonfinite(_token: str) -> Any:
    raise ValueError("non-finite JSON constant")


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate JSON key")
    return out


def _decode_json_object(raw: bytes) -> dict[str, Any] | None:
    try:
        parsed = json.loads(
            raw.decode("utf-8", errors="strict"),
            parse_constant=_reject_nonfinite,
            object_pairs_hook=_unique_object_pairs,
        )
    except UnicodeDecodeError, ValueError, RecursionError:
        return None
    return parsed if type(parsed) is dict else None


def _parse_page(
    raw_page: Any, expected_num: int, allowed_sources: frozenset[str], max_ms: float
) -> PageOCR:
    if type(raw_page) is not dict or raw_page.keys() != _PAGE_KEYS:
        raise OCRError("ocr_worker_failed")
    num, src, text = raw_page["page_number"], raw_page["source"], raw_page["text"]
    conf = _float_in_range(raw_page["confidence"], 0.0, 1.0)
    ms = _float_in_range(raw_page["elapsed_ms"], 0.0, max_ms)
    if (
        type(num) is not int
        or num != expected_num
        or type(src) is not str
        or src not in allowed_sources
        or type(text) is not str
        or len(text) > MAX_OUTPUT_CHARS
        or not _is_valid_utf8_str(text)
        or conf is None
        or ms is None
    ):
        raise OCRError("ocr_worker_failed")
    return PageOCR(num, src, text, conf, ms)  # type: ignore[arg-type]


def _validate_pages(
    raw_pages: Any, page_count: int, truncated: bool, expected_mime: str, max_ms: float
) -> tuple[PageOCR, ...]:
    if type(raw_pages) is not list:
        raise OCRError("ocr_worker_failed")
    count_ok = (
        1 <= len(raw_pages) <= page_count if truncated else len(raw_pages) == page_count
    )
    if not count_ok or (expected_mime != "application/pdf" and len(raw_pages) != 1):
        raise OCRError("ocr_worker_failed")
    sources = (
        PDF_PAGE_SOURCES if expected_mime == "application/pdf" else IMAGE_PAGE_SOURCES
    )
    pages: list[PageOCR] = []
    total_chars = 0
    for idx, raw_page in enumerate(raw_pages):
        page = _parse_page(raw_page, idx + 1, sources, max_ms)
        total_chars += len(page.text)
        if total_chars > MAX_OUTPUT_CHARS:
            raise OCRError("ocr_worker_failed")
        pages.append(page)
    return tuple(pages)


def parse_and_validate_wire_response(
    *,
    returncode: int,
    raw_stdout: bytes,
    expected_mime: str,
    max_pages: int,
    timeout_seconds: float,
    parent_elapsed_ms: float,
) -> OCRResult:
    """Validate child exit code and stdout strictly under OCR Wire Contract v1."""
    if returncode == STRUCTURED_ERROR_EXIT_CODE:
        err = _decode_json_object(raw_stdout)
        if (
            err is None
            or err.keys() != _ERROR_KEYS
            or type(err["schema_version"]) is not int
            or err["schema_version"] != WIRE_SCHEMA_VERSION
            or type(err["error_code"]) is not str
            or err["error_code"] not in OCR_CHILD_ERROR_CODES
        ):
            raise OCRError("ocr_worker_failed")
        raise OCRError(err["error_code"])
    if returncode != 0:
        raise OCRError("ocr_worker_failed")

    obj = _decode_json_object(raw_stdout)
    if obj is None or obj.keys() != _SUCCESS_KEYS:
        raise OCRError("ocr_worker_failed")

    max_ms = max(0.0, float(timeout_seconds)) * 1000.0 + MAX_ELAPSED_SLACK_MS
    ver, mime, page_count = obj["schema_version"], obj["mime"], obj["page_count"]
    truncated, backend = obj["truncated"], obj["backend"]
    child_ms = _float_in_range(obj["elapsed_ms"], 0.0, max_ms)
    peak_rss = _float_in_range(obj["peak_rss_mb"], 0.0, MAX_REPORTED_RSS_MB)
    if (
        type(ver) is not int
        or ver != WIRE_SCHEMA_VERSION
        or type(mime) is not str
        or mime not in OCR_ALLOWED_MIMES
        or mime != expected_mime
        or type(page_count) is not int
        or not (1 <= page_count <= max_pages)
        or (expected_mime != "application/pdf" and page_count != 1)
        or type(truncated) is not bool
        or child_ms is None
        or peak_rss is None
        or type(backend) is not str
        or backend != _CHILD_BACKEND
    ):
        raise OCRError("ocr_worker_failed")

    pages = _validate_pages(obj["pages"], page_count, truncated, expected_mime, max_ms)
    joined = obj["text"]
    if (
        type(joined) is not str
        or len(joined) > MAX_OUTPUT_CHARS
        or joined != "\n\n".join(p.text for p in pages if p.text)
    ):
        raise OCRError("ocr_worker_failed")
    return OCRResult(
        mime,
        page_count,
        pages,
        joined,
        truncated,
        round(parent_elapsed_ms, 2),
        peak_rss,
        _RESULT_BACKEND,
    )


def _close_quietly(stream: Any, sel: selectors.BaseSelector | None = None) -> None:
    if stream is None:
        return
    if sel is not None:
        with suppress(KeyError, ValueError):
            sel.unregister(stream)
    if not stream.closed:
        with suppress(OSError):
            stream.close()


def _target_pgid(proc: subprocess.Popen[bytes]) -> int | None:
    if (
        not (_HAS_POSIX_WAITID and isinstance(proc, _REAL_POPEN))
        or proc.returncode is not None
    ):
        return None
    pid, own = proc.pid, os.getpgrp()
    if type(pid) is not int or pid <= 0 or pid in (os.getpid(), own):
        return None
    try:
        pgid = os.getpgid(pid)
    except OSError:
        return pid  # Unreaped zombie may still have live descendants in PGID == pid.
    return None if (pgid <= 0 or pgid == own) else pgid


def _drain_pipes_bounded(proc: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + _DRAIN_GRACE_S
    streams = [s for s in (proc.stdout, proc.stderr) if s is not None and not s.closed]
    for s in streams:
        with suppress(OSError, ValueError):
            os.set_blocking(s.fileno(), False)
    drained = 0
    while streams and time.monotonic() < deadline and drained < _DRAIN_MAX_BYTES:
        open_next = []
        for s in streams:
            try:
                chunk = os.read(s.fileno(), _PIPE_CHUNK)
            except BlockingIOError:
                open_next.append(s)
                continue
            except OSError:
                continue
            if chunk:
                drained += len(chunk)
                open_next.append(s)
        streams = open_next
        if streams:
            time.sleep(0.01)


def _kill_process_group(
    proc: subprocess.Popen[bytes], *, pgid: int | None = None
) -> None:
    if proc.returncode is not None:
        return
    target = pgid if pgid is not None else _target_pgid(proc)
    if target is not None and target > 0 and target != os.getpgrp():
        with suppress(OSError):
            os.killpg(target, signal.SIGKILL)
    with suppress(OSError):
        proc.kill()


class _SubprocessCancelController:
    """Race-safe cancellation and active-process-group coordinator.

    Invariants:
    - Child spawn + PGID registration happen under `_lock` only while not
      cancelled, preventing TOCTOU between cancel check and `subprocess.Popen`.
    - `cancel()` sends `SIGKILL` to registered process groups only under `_lock`.
    - `unregister_before_reap(proc)` removes `proc` under `_lock` strictly
      before `proc.wait()` reaps it, preventing PID/PGID reuse races.
    """

    __slots__ = ("_active", "_event", "_lock")

    def __init__(self, event: threading.Event | None = None) -> None:
        self._lock = threading.Lock()
        self._event = event if event is not None else threading.Event()
        self._active: dict[subprocess.Popen[bytes], int | None] = {}

    @property
    def event(self) -> threading.Event:
        return self._event

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def spawn(
        self, cmd: Sequence[str]
    ) -> tuple[subprocess.Popen[bytes], int | None] | None:
        with self._lock:
            if self._event.is_set():
                raise ProcessingCancelledError()
            try:
                proc: subprocess.Popen[bytes] = subprocess.Popen(
                    list(cmd),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
            except OSError:
                return None
            pgid = _target_pgid(proc)
            self._active[proc] = pgid
            return proc, pgid

    def unregister_before_reap(
        self, proc: subprocess.Popen[bytes]
    ) -> tuple[bool, int | None]:
        """Remove `proc` before reaping; return `(cancelled, registered_pgid)`."""
        with self._lock:
            pgid = self._active.pop(proc, None)
            return self._event.is_set(), pgid

    def cancel(self) -> None:
        """Mark cancelled and immediately SIGKILL active unreaped process groups."""
        with self._lock:
            self._event.set()
            for proc, pgid in tuple(self._active.items()):
                _kill_process_group(proc, pgid=pgid)

    def reset(self) -> None:
        """Clear cancellation state for a new processing cycle."""
        with self._lock:
            self._event.clear()


def _cleanup_process(
    proc: subprocess.Popen[bytes],
    sel: selectors.BaseSelector,
    *,
    pgid: int | None,
    succeeded: bool,
) -> None:
    # Kill the registered process group unconditionally (including on success)
    # while the unreaped leader prevents PGID reuse, then reap the leader.
    _kill_process_group(proc, pgid=pgid)
    _close_quietly(proc.stdin, sel)
    if not succeeded:
        _drain_pipes_bounded(proc)
    _close_quietly(proc.stdout, sel)
    _close_quietly(proc.stderr, sel)
    if proc.returncode is None:
        with suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=_WAIT_GRACE_S)
            return
        with suppress(OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait(timeout=_WAIT_GRACE_S)


def _is_event_set(event: threading.Event | None) -> bool:
    return event is not None and event.is_set()


def _wait_exit_fallback(
    proc: subprocess.Popen[bytes],
    deadline: float,
    cancel_event: threading.Event | None,
) -> tuple[int | None, bool, bool]:
    while True:
        if _is_event_set(cancel_event):
            return None, False, True
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return None, True, False
        step = min(remaining, 0.05) if cancel_event is not None else remaining
        try:
            return proc.wait(timeout=step), False, False
        except subprocess.TimeoutExpired:
            if cancel_event is None:
                return None, True, False


def _decode_waitid_status(info: Any) -> int | None:
    if info.si_code == os.CLD_EXITED:
        return int(info.si_status)
    if info.si_code in (os.CLD_KILLED, os.CLD_DUMPED):
        return -int(info.si_status)
    return None


def _sleep_cancelable(delay: float, cancel_event: threading.Event | None) -> bool:
    if cancel_event is not None:
        return cancel_event.wait(timeout=delay)
    time.sleep(delay)
    return False


def _wait_exit_without_reap(
    proc: subprocess.Popen[bytes],
    deadline: float,
    *,
    cancel_event: threading.Event | None = None,
) -> tuple[int | None, bool, bool]:
    if not (_HAS_POSIX_WAITID and isinstance(proc, _REAL_POPEN)):
        return _wait_exit_fallback(proc, deadline, cancel_event)
    delay = 0.0005
    while True:
        if _is_event_set(cancel_event):
            return None, False, True
        try:
            info = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
        except OSError:
            return None, False, _is_event_set(cancel_event)
        if info is not None:
            if _is_event_set(cancel_event):
                return None, False, True
            return _decode_waitid_status(info), False, False
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return None, True, False
        if _sleep_cancelable(min(delay, remaining), cancel_event):
            return None, False, True
        delay = min(delay * 2, 0.02)


def _read_nb(fileobj: Any, size: int, sel: selectors.BaseSelector) -> bytes | None:
    try:
        chunk = os.read(fileobj.fileno(), size)
    except BlockingIOError:
        return None
    except OSError:
        chunk = b""
    if not chunk:
        _close_quietly(fileobj, sel)
        return b""
    return chunk


def _write_nb(
    fileobj: Any, view: memoryview, offset: int, sel: selectors.BaseSelector
) -> int:
    try:
        written = os.write(fileobj.fileno(), view[offset : offset + _PIPE_CHUNK])
    except BlockingIOError:
        return offset
    except BrokenPipeError, OSError:
        _close_quietly(fileobj, sel)
        return len(view)
    offset += max(0, written)
    if offset >= len(view):
        _close_quietly(fileobj, sel)
    return offset


def _register_pipes(
    proc: subprocess.Popen[bytes], sel: selectors.BaseSelector, has_stdin: bool
) -> None:
    assert (
        proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    )
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        os.set_blocking(stream.fileno(), False)
    if has_stdin:
        sel.register(proc.stdin, selectors.EVENT_WRITE, data="stdin")
    else:
        _close_quietly(proc.stdin)
    sel.register(proc.stdout, selectors.EVENT_READ, data="stdout")
    sel.register(proc.stderr, selectors.EVENT_READ, data="stderr")


def _read_pipe_event(
    key: selectors.SelectorKey,
    sel: selectors.BaseSelector,
    stdout_buf: bytearray,
    stderr_seen: int,
    *,
    max_stdout: int,
    max_stderr: int,
) -> tuple[int, str | None]:
    budget = (
        min(_PIPE_CHUNK, max(1, max_stdout - len(stdout_buf) + 1))
        if key.data == "stdout"
        else _PIPE_CHUNK
    )
    chunk = _read_nb(key.fileobj, budget, sel)
    if not chunk:
        return stderr_seen, None
    if key.data == "stdout":
        if len(stdout_buf) + len(chunk) > max_stdout:
            return stderr_seen, "ocr_worker_failed"
        stdout_buf.extend(chunk)
        return stderr_seen, None
    stderr_seen += len(chunk)
    if stderr_seen > max_stderr:
        return stderr_seen, "ocr_worker_failed"
    return stderr_seen, None


def _pump_pipes(
    proc: subprocess.Popen[bytes],
    sel: selectors.BaseSelector,
    view: memoryview,
    *,
    deadline: float,
    max_stdout: int,
    max_stderr: int,
    cancel_event: threading.Event | None = None,
) -> tuple[bytearray, str | None, bool]:
    _register_pipes(proc, sel, len(view) > 0)

    stdout_buf = bytearray()
    stdin_offset = stderr_seen = 0
    while sel.get_map():
        if _is_event_set(cancel_event):
            return stdout_buf, None, True
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return stdout_buf, "ocr_timeout", False
        for key, _mask in sel.select(timeout=min(remaining, 0.05)):
            if _is_event_set(cancel_event):
                return stdout_buf, None, True
            if key.data == "stdin":
                stdin_offset = _write_nb(key.fileobj, view, stdin_offset, sel)
                continue
            stderr_seen, error_code = _read_pipe_event(
                key,
                sel,
                stdout_buf,
                stderr_seen,
                max_stdout=max_stdout,
                max_stderr=max_stderr,
            )
            if error_code is not None:
                return stdout_buf, error_code, False
    return stdout_buf, None, _is_event_set(cancel_event)


@dataclass(frozen=True, slots=True)
class _SubprocessRunResult:
    result: OCRResult | None = None
    error_code: str | None = None
    cancelled: bool = False


def _spawn_ocr_process(
    cmd: Sequence[str],
    controller: _SubprocessCancelController | None,
) -> tuple[subprocess.Popen[bytes], int | None] | None:
    if controller is not None:
        return controller.spawn(cmd)
    try:
        proc = subprocess.Popen(
            list(cmd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError:
        return None
    return proc, _target_pgid(proc)


def _finalize_subprocess_result(
    proc: subprocess.Popen[bytes],
    stdout_buf: bytearray,
    *,
    mime: str,
    max_pages: int,
    timeout_seconds: float,
    started: float,
    deadline: float,
    cancel_event: threading.Event | None,
) -> _SubprocessRunResult:
    rc, timed_out, cancelled = _wait_exit_without_reap(
        proc, deadline, cancel_event=cancel_event
    )
    if cancelled:
        return _SubprocessRunResult(cancelled=True)
    if timed_out:
        return _SubprocessRunResult(error_code="ocr_timeout")
    if rc is None:
        return _SubprocessRunResult(error_code="ocr_worker_failed")
    try:
        result = parse_and_validate_wire_response(
            returncode=rc,
            raw_stdout=bytes(stdout_buf),
            expected_mime=mime,
            max_pages=max_pages,
            timeout_seconds=timeout_seconds,
            parent_elapsed_ms=(time.monotonic() - started) * 1000.0,
        )
    except OCRError as exc:
        if _is_event_set(cancel_event):
            return _SubprocessRunResult(cancelled=True)
        return _SubprocessRunResult(error_code=exc.code)
    if _is_event_set(cancel_event):
        return _SubprocessRunResult(cancelled=True)
    return _SubprocessRunResult(result=result)


def _resolve_cancel_controller(
    cancel_event: threading.Event | None,
    controller: _SubprocessCancelController | None,
) -> _SubprocessCancelController | None:
    if controller is not None:
        return controller
    if cancel_event is not None:
        return _SubprocessCancelController(cancel_event)
    return None


def _run_spawned_process(
    proc: subprocess.Popen[bytes],
    pgid: int | None,
    sel: selectors.BaseSelector,
    view: memoryview,
    *,
    controller: _SubprocessCancelController | None,
    mime: str,
    max_pages: int,
    timeout_seconds: float,
    max_stdout_bytes: int,
    max_stderr_bytes: int,
    started: float,
    deadline: float,
) -> _SubprocessRunResult:
    event = controller.event if controller is not None else None
    outcome = _SubprocessRunResult()
    try:
        stdout_buf, error_code, cancelled = _pump_pipes(
            proc,
            sel,
            view,
            deadline=deadline,
            max_stdout=max_stdout_bytes,
            max_stderr=max_stderr_bytes,
            cancel_event=event,
        )
        if cancelled:
            outcome = _SubprocessRunResult(cancelled=True)
        elif error_code is not None:
            outcome = _SubprocessRunResult(error_code=error_code)
        else:
            outcome = _finalize_subprocess_result(
                proc,
                stdout_buf,
                mime=mime,
                max_pages=max_pages,
                timeout_seconds=timeout_seconds,
                started=started,
                deadline=deadline,
                cancel_event=event,
            )
    finally:
        if controller is not None:
            cancelled_now, reg_pgid = controller.unregister_before_reap(proc)
            if reg_pgid is not None:
                pgid = reg_pgid
            if cancelled_now:
                outcome = _SubprocessRunResult(cancelled=True)
        _cleanup_process(
            proc,
            sel,
            pgid=pgid,
            succeeded=outcome.result is not None,
        )
    return outcome


def run_ocr_subprocess(
    cmd: Sequence[str],
    data: bytes | bytearray | memoryview,
    mime: str,
    *,
    max_bytes: int = MAX_OCR_BYTES,
    max_pages: int = MAX_OCR_PAGES,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_stdout_bytes: int = MAX_STDOUT_BYTES,
    max_stderr_bytes: int = MAX_STDERR_BYTES,
    cancel_event: threading.Event | None = None,
    _controller: _SubprocessCancelController | None = None,
) -> OCRResult:
    """Run one isolated OCR worker enforcing Wire Contract v1 and pgroup cleanup."""
    view = validate_ocr_request(
        data,
        mime,
        max_bytes=max_bytes,
        max_pages=max_pages,
        timeout_seconds=timeout_seconds,
    )
    _validate_pipe_caps(max_stdout_bytes, max_stderr_bytes)
    controller = _resolve_cancel_controller(cancel_event, _controller)
    if controller is not None and controller.is_cancelled():
        raise ProcessingCancelledError()
    started = time.monotonic()
    deadline = started + float(timeout_seconds)

    with selectors.DefaultSelector() as sel:
        spawned = _spawn_ocr_process(cmd, controller)
        if spawned is None:
            raise OCRError("ocr_worker_failed")
        proc, pgid = spawned
        outcome = _run_spawned_process(
            proc,
            pgid,
            sel,
            view,
            controller=controller,
            mime=mime,
            max_pages=max_pages,
            timeout_seconds=timeout_seconds,
            max_stdout_bytes=max_stdout_bytes,
            max_stderr_bytes=max_stderr_bytes,
            started=started,
            deadline=deadline,
        )

    if outcome.cancelled or (controller is not None and controller.is_cancelled()):
        raise ProcessingCancelledError()
    if outcome.result is None:
        raise OCRError(outcome.error_code or "ocr_worker_failed")
    return outcome.result


class FakeOCRBackend:
    """Deterministic platform-independent OCR seam for tests and Linux CI."""

    __slots__ = ("_cancel_event", "_canned")

    def __init__(self, canned: dict[str, str] | None = None) -> None:
        self._canned: dict[str, str] = dict(canned) if canned is not None else {}
        self._cancel_event = threading.Event()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def cancel(self) -> None:
        self._cancel_event.set()

    def reset_cancel(self) -> None:
        self._cancel_event.clear()

    def recognize(
        self,
        data: bytes,
        mime: str,
        *,
        max_bytes: int = MAX_OCR_BYTES,
        max_pages: int = MAX_OCR_PAGES,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> OCRResult:
        started = time.monotonic()
        raw = validate_ocr_request(
            data,
            mime,
            max_bytes=max_bytes,
            max_pages=max_pages,
            timeout_seconds=timeout_seconds,
        ).tobytes()
        if self._cancel_event.is_set():
            raise ProcessingCancelledError()
        triggers = (
            _FAKE_PDF_TRIGGERS if mime == "application/pdf" else _FAKE_IMG_TRIGGERS
        )
        for prefix, code in triggers:
            if raw.startswith(prefix):
                raise OCRError(code)
        if mime == "application/pdf" and not raw.startswith(b"%PDF-"):
            raise OCRError("corrupt_pdf")
        if mime != "application/pdf" and not raw:
            raise OCRError("corrupt_image")

        text = self._canned.get(mime, f"FAKE OCR OUTPUT ({mime}, {len(raw)} bytes)")
        truncated = len(text) > MAX_OUTPUT_CHARS
        text = text[:MAX_OUTPUT_CHARS] if truncated else text
        ms = round((time.monotonic() - started) * 1000.0, 2)
        return OCRResult(
            mime,
            1,
            (PageOCR(1, "fake", text, 1.0, ms),),
            text,
            truncated,
            ms,
            _current_peak_rss_mb(),
            "fake",
        )


class UnsupportedPlatformOCRBackend:
    """Fail-closed production OCR backend on non-Darwin platforms."""

    __slots__ = ("_cancel_event",)

    def __init__(self) -> None:
        self._cancel_event = threading.Event()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def cancel(self) -> None:
        self._cancel_event.set()

    def reset_cancel(self) -> None:
        self._cancel_event.clear()

    def recognize(
        self,
        data: bytes,
        mime: str,
        *,
        max_bytes: int = MAX_OCR_BYTES,
        max_pages: int = MAX_OCR_PAGES,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> OCRResult:
        validate_ocr_request(
            data,
            mime,
            max_bytes=max_bytes,
            max_pages=max_pages,
            timeout_seconds=timeout_seconds,
        )
        if self._cancel_event.is_set():
            raise ProcessingCancelledError()
        raise OCRError("ocr_worker_failed")


class SubprocessOCRBackend:
    """Per-document isolated Darwin PyObjC OCR subprocess backend."""

    __slots__ = ("_base_cmd", "_cancel", "_max_stderr_bytes", "_max_stdout_bytes")

    def __init__(
        self,
        *,
        worker_command: Sequence[str] | None = None,
        max_stdout_bytes: int = MAX_STDOUT_BYTES,
        max_stderr_bytes: int = MAX_STDERR_BYTES,
    ) -> None:
        _validate_pipe_caps(max_stdout_bytes, max_stderr_bytes)
        if worker_command is not None:
            self._base_cmd = tuple(worker_command)
            if not self._base_cmd:
                raise ValueError("worker_command must be non-empty")
        else:
            self._base_cmd = (sys.executable, "-I", "-B", "-m", WORKER_MODULE)
        self._max_stdout_bytes = max_stdout_bytes
        self._max_stderr_bytes = max_stderr_bytes
        self._cancel = _SubprocessCancelController()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel.is_cancelled()

    def cancel(self) -> None:
        """Request operational cancellation and SIGKILL any active child process group."""
        self._cancel.cancel()

    def reset_cancel(self) -> None:
        """Clear operational cancellation before starting a new processing cycle."""
        self._cancel.reset()

    def recognize(
        self,
        data: bytes,
        mime: str,
        *,
        max_bytes: int = MAX_OCR_BYTES,
        max_pages: int = MAX_OCR_PAGES,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> OCRResult:
        cmd = [
            *self._base_cmd,
            "--mime",
            mime,
            "--max-bytes",
            str(max_bytes),
            "--max-pages",
            str(max_pages),
            "--timeout",
            str(timeout_seconds),
        ]
        return run_ocr_subprocess(
            cmd,
            data,
            mime,
            max_bytes=max_bytes,
            max_pages=max_pages,
            timeout_seconds=timeout_seconds,
            max_stdout_bytes=self._max_stdout_bytes,
            max_stderr_bytes=self._max_stderr_bytes,
            _controller=self._cancel,
        )


def default_ocr_backend(*, platform: str | None = None) -> CancellableOCRBackend:
    """Select isolated Darwin OCR on macOS and fail closed elsewhere."""
    target = sys.platform if platform is None else platform
    return (
        SubprocessOCRBackend()
        if target == "darwin"
        else UnsupportedPlatformOCRBackend()
    )
