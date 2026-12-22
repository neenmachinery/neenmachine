"""Focused protocol mutation, Linux fake seam, and Darwin local OCR tests (NM-268 S2a).

All tests run strictly offline against synthetic in-memory fixtures or real isolated
subprocesses in `tmp_path`; zero real/private documents, Keychain, or network calls.
"""

from __future__ import annotations

import json
import os
import signal
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path
from typing import Any

import pytest
from nm_core.errors import SafeError
from nm_svc_documents import (
    DEFAULT_TIMEOUT_SECONDS,
    MAX_OCR_BYTES,
    MAX_OCR_PAGES,
    MAX_OUTPUT_CHARS,
    OCR_CHILD_ERROR_CODES,
    OCR_ERROR_CODES,
    OCRError,
    OCRResult,
    PageOCR,
    SubprocessOCRBackend,
    UnsupportedPlatformOCRBackend,
    VaultError,
    default_ocr_backend,
)
from nm_svc_documents.ocr import (
    MAX_STDERR_BYTES,
    MAX_STDOUT_BYTES,
    STRUCTURED_ERROR_EXIT_CODE,
    WIRE_SCHEMA_VERSION,
)

STDERR_CANARY = "NM268_STDERR_CANARY_NEVER_SURFACE"
STDOUT_CANARY = "NM268_STDOUT_CANARY_NEVER_SURFACE"
OCR_TEXT_CANARY = "NM268_EXTRACTED_TEXT_CANARY_9944"

_MUTANT_WORKER_CODE = r"""
import json, os, signal, subprocess, sys, time
from pathlib import Path

mode, spec = sys.argv[1], json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
if spec.get("pid_file"):
    Path(spec["pid_file"]).write_text(str(os.getpid()), encoding="utf-8")
if not spec.get("skip_stdin", False):
    _ = sys.stdin.buffer.read()

def spawn_gc(hold_stdio: bool) -> None:
    gc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL,
        stdout=sys.stdout if hold_stdio else subprocess.DEVNULL,
        stderr=sys.stderr if hold_stdio else subprocess.DEVNULL,
    )
    Path(spec["grandchild_pid_file"]).write_text(str(gc.pid), encoding="utf-8")

if mode == "raw":
    if spec.get("grandchild_pid_file"):
        spawn_gc(False)
    if spec.get("stderr_text"):
        sys.stderr.write(spec["stderr_text"]); sys.stderr.flush()
    if spec.get("stderr_repeat_kb"):
        chunk = (spec["stderr_canary"] + " ") * 64 + "\n"
        written, target = 0, int(spec["stderr_repeat_kb"]) * 1024
        while written < target:
            sys.stderr.write(chunk); written += len(chunk)
        sys.stderr.flush()
    if "stdout_hex" in spec:
        sys.stdout.buffer.write(bytes.fromhex(spec["stdout_hex"])); sys.stdout.buffer.flush()
    elif "stdout_text" in spec:
        sys.stdout.write(spec["stdout_text"]); sys.stdout.flush()
    raise SystemExit(int(spec.get("exit_code", 0)))

if mode == "stdout_infinite":
    if spec.get("grandchild_pid_file"):
        spawn_gc(True)
    try:
        while True:
            sys.stdout.buffer.write(b"A" * 16384); sys.stdout.buffer.flush()
    except BrokenPipeError:
        pass
    raise SystemExit(0)

if mode == "signal":
    if spec.get("grandchild_pid_file"):
        spawn_gc(False)
    sys.stderr.write(f"signal death {spec['stderr_canary']}\n"); sys.stderr.flush()
    os.kill(os.getpid(), int(spec["signal"]))
    time.sleep(5)
    raise SystemExit(1)

if mode == "timeout_grandchild":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    spawn_gc(True)
    sys.stdout.write('{"partial":"' + spec["stdout_canary"]); sys.stdout.flush()
    sys.stderr.write(f"hanging {spec['stderr_canary']}\n"); sys.stderr.flush()
    time.sleep(30)
    raise SystemExit(0)

raise SystemExit(99)
"""


def _assert_fixed_ocr_error(exc: OCRError, expected: str) -> None:
    assert isinstance(exc, VaultError) and isinstance(exc, SafeError)
    assert exc.code == expected and str(exc) == expected and exc.args == (expected,)
    assert exc.__cause__ is None and exc.__context__ is None
    rendered = f"{exc!s} {exc!r}"
    for secret in (STDERR_CANARY, STDOUT_CANARY, OCR_TEXT_CANARY):
        assert secret not in rendered


def _wait_pid_dead(pid: int, grace: float = 1.0) -> bool:
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            pass
        time.sleep(0.01)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def _page(
    num: int,
    source: str = "embedded",
    text: str = "TEXT",
    confidence: Any = 1.0,
    elapsed_ms: Any = 5.0,
) -> dict[str, Any]:
    return {
        "page_number": num,
        "source": source,
        "text": text,
        "confidence": confidence,
        "elapsed_ms": elapsed_ms,
    }


def _payload(**overrides: Any) -> dict[str, Any]:
    pages = overrides.pop(
        "pages",
        [
            _page(1, "embedded", "PAGE ONE TEXT", 1.0, 5.0),
            _page(2, "vision", "PAGE TWO TEXT", 0.95, 7.5),
        ],
    )
    base: dict[str, Any] = {
        "schema_version": WIRE_SCHEMA_VERSION,
        "mime": "application/pdf",
        "page_count": len(pages),
        "pages": pages,
        "text": "\n\n".join(p["text"] for p in pages if p.get("text")),
        "truncated": False,
        "elapsed_ms": 12.5,
        "peak_rss_mb": 42.0,
        "backend": "pyobjc",
    }
    base.update(overrides)
    return base


def _mutant_backend(
    tmp_path: Path,
    *,
    mode: str,
    spec: dict[str, Any],
    max_stdout_bytes: int = 128 * 1024,
    max_stderr_bytes: int = 16 * 1024,
) -> SubprocessOCRBackend:
    worker = tmp_path / "mutant_ocr_worker.py"
    if not worker.exists():
        worker.write_text(_MUTANT_WORKER_CODE, encoding="utf-8")
    spec_file = tmp_path / f"spec-{mode}-{time.monotonic_ns()}.json"
    spec_file.write_text(
        json.dumps(
            {"stderr_canary": STDERR_CANARY, "stdout_canary": STDOUT_CANARY, **spec}
        ),
        encoding="utf-8",
    )
    return SubprocessOCRBackend(
        worker_command=(sys.executable, str(worker), mode, str(spec_file)),
        max_stdout_bytes=max_stdout_bytes,
        max_stderr_bytes=max_stderr_bytes,
    )


# ---------------------------------------------------------------------------
# 1. Platform-independent seam, Linux fake & import isolation
# ---------------------------------------------------------------------------


def test_linux_import_seam_loads_no_macos_modules_and_fake_works() -> None:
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
import nm_svc_documents.ocr
import nm_svc_documents.ocr_worker
from nm_svc_documents import (
    FakeOCRBackend,
    MAX_OUTPUT_CHARS,
    OCR_ALLOWED_MIMES,
    OCRError,
    UnsupportedPlatformOCRBackend,
    default_ocr_backend,
)

prod = default_ocr_backend(platform="linux")
assert isinstance(prod, UnsupportedPlatformOCRBackend)
try:
    prod.recognize(b"%PDF-1.7\\nsynth", "application/pdf")
except OCRError as exc:
    assert exc.code == "ocr_worker_failed" and exc.__cause__ is None and exc.__context__ is None
else:
    raise AssertionError("expected fail-closed OCRError on linux")

fake = FakeOCRBackend(canned={"image/png": "SYNTHETIC PNG TEXT"})
for mime in sorted(OCR_ALLOWED_MIMES):
    payload = b"%PDF-1.7\\nsynth" if mime == "application/pdf" else b"IMG-BYTES"
    res = fake.recognize(payload, mime)
    assert res.mime == mime and res.backend == "fake" and res.page_count == 1
    assert len(res.pages) == 1 and res.pages[0].source == "fake" and res.pages[0].confidence == 1.0
assert fake.recognize(b"IMG-BYTES", "image/png").text == "SYNTHETIC PNG TEXT"

trunc = FakeOCRBackend(canned={"image/png": "A" * (MAX_OUTPUT_CHARS + 50)}).recognize(b"IMG", "image/png")
assert trunc.truncated is True and len(trunc.text) == MAX_OUTPUT_CHARS

for payload, mime, expected in (
    (b"x" * 64, "image/png", "file_too_large"),
    (b"hello", "application/x-executable", "unsupported_mime"),
    (b"not-a-pdf", "application/pdf", "corrupt_pdf"),
    (b"%FAKE-LOCKED-PDF", "application/pdf", "password_protected_pdf"),
    (b"%FAKE-OVER-PAGES", "application/pdf", "page_limit_exceeded"),
    (b"%FAKE-IMAGE-DIMS", "image/png", "image_dimensions_exceeded"),
    (b"%FAKE-CORRUPT-IMAGE", "image/jpeg", "corrupt_image"),
    (b"", "image/webp", "corrupt_image"),
):
    try:
        fake.recognize(payload, mime, max_bytes=32)
    except OCRError as exc:
        assert exc.code == expected and str(exc) == expected
    else:
        raise AssertionError(f"expected {expected}")

assert [m for m in sys.modules if m.split(".", 1)[0] in BlockMacOS.BLOCKED] == []
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_ocr_error_redaction_and_parent_prechecks() -> None:
    for code in sorted(OCR_ERROR_CODES):
        _assert_fixed_ocr_error(OCRError(code), code)
    with pytest.raises(ValueError):
        OCRError("not_allowlisted")
    with pytest.raises(TypeError):
        OCRError("corrupt_pdf", "detail forbidden")  # type: ignore[call-arg]

    page = PageOCR(1, "vision", OCR_TEXT_CANARY, 0.99, 10.0)
    result = OCRResult(
        "image/png", 1, (page,), OCR_TEXT_CANARY, False, 10.0, 40.0, "pyobjc-subprocess"
    )
    assert OCR_TEXT_CANARY not in f"{page!r} {page!s} {result!r} {result!s}"
    assert result.text == OCR_TEXT_CANARY and page.text == OCR_TEXT_CANARY

    assert isinstance(default_ocr_backend(platform="darwin"), SubprocessOCRBackend)
    assert isinstance(
        default_ocr_backend(platform="linux"), UnsupportedPlatformOCRBackend
    )

    backend = SubprocessOCRBackend(worker_command=("/nonexistent-must-not-spawn",))
    with pytest.raises(OCRError) as exc_mime:
        backend.recognize(b"hello", "application/x-executable")
    _assert_fixed_ocr_error(exc_mime.value, "unsupported_mime")

    with pytest.raises(OCRError) as exc_size:
        backend.recognize(b"x" * 33, "image/png", max_bytes=32)
    _assert_fixed_ocr_error(exc_size.value, "file_too_large")

    for bad_kwargs in (
        {"max_bytes": 0},
        {"max_bytes": MAX_OCR_BYTES + 1},
        {"max_bytes": True},
        {"max_pages": 0},
        {"max_pages": MAX_OCR_PAGES + 1},
        {"timeout_seconds": 0.0},
        {"timeout_seconds": DEFAULT_TIMEOUT_SECONDS + 1.0},
        {"timeout_seconds": float("nan")},
    ):
        with pytest.raises(ValueError):
            backend.recognize(b"%PDF-1.7", "application/pdf", **bad_kwargs)  # type: ignore[arg-type]

    for bad_init in (
        {"max_stdout_bytes": MAX_STDOUT_BYTES + 1},
        {"max_stderr_bytes": MAX_STDERR_BYTES + 1},
        {"worker_command": ()},
    ):
        with pytest.raises(ValueError):
            SubprocessOCRBackend(**bad_init)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Wire Contract v1 protocol & process-supervision mutation tests
# ---------------------------------------------------------------------------


def test_subprocess_valid_baseline_and_truncated_result(tmp_path: Path) -> None:
    backend = _mutant_backend(
        tmp_path,
        mode="raw",
        spec={
            "stdout_text": json.dumps(_payload()),
            "stderr_text": f"warning {STDERR_CANARY}\n",
            "exit_code": 0,
        },
    )
    res = backend.recognize(b"%PDF-1.7\nsynth", "application/pdf")
    assert res.mime == "application/pdf" and res.page_count == 2
    assert [p.source for p in res.pages] == ["embedded", "vision"]
    assert res.text == "PAGE ONE TEXT\n\nPAGE TWO TEXT"
    assert res.backend == "pyobjc-subprocess"
    assert STDERR_CANARY not in res.text and STDERR_CANARY not in repr(res)

    trunc_backend = _mutant_backend(
        tmp_path,
        mode="raw",
        spec={
            "stdout_text": json.dumps(
                _payload(
                    pages=[_page(1, "embedded", "PAGE ONE TEXT")],
                    page_count=2,
                    truncated=True,
                )
            ),
            "exit_code": 0,
        },
    )
    trunc = trunc_backend.recognize(b"%PDF-1.7\nsynth", "application/pdf")
    assert trunc.truncated is True and trunc.page_count == 2 and len(trunc.pages) == 1


@pytest.mark.parametrize("code", sorted(OCR_CHILD_ERROR_CODES))
def test_subprocess_allowlisted_child_errors_on_exit_2(
    tmp_path: Path, code: str
) -> None:
    backend = _mutant_backend(
        tmp_path,
        mode="raw",
        spec={
            "stdout_text": json.dumps(
                {"schema_version": WIRE_SCHEMA_VERSION, "error_code": code}
            ),
            "stderr_text": f"debug {STDERR_CANARY}\n",
            "exit_code": STRUCTURED_ERROR_EXIT_CODE,
        },
    )
    with pytest.raises(OCRError) as exc_info:
        backend.recognize(b"%PDF-1.7\nsynth", "application/pdf")
    _assert_fixed_ocr_error(exc_info.value, code)


def _protocol_mutation_cases() -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    cases: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    j = json.dumps

    def add(
        name: str,
        spec: dict[str, Any],
        *,
        mime: str = "application/pdf",
        data: bytes = b"%PDF-1.7\nsynth",
        max_pages: int = 100,
        max_stdout_bytes: int = 128 * 1024,
    ) -> None:
        opts = {
            "mime": mime,
            "data": data,
            "max_pages": max_pages,
            "max_stdout_bytes": max_stdout_bytes,
        }
        cases.append((name, spec, opts))

    # Malformed JSON / UTF-8 / lone surrogate
    add(
        "truncated_json_exit0",
        {
            "stdout_text": '{"schema_version":1,"mime":"' + STDOUT_CANARY,
            "stderr_text": STDERR_CANARY,
        },
    )
    add("invalid_utf8_exit0", {"stdout_hex": "fffe8081", "stderr_text": STDERR_CANARY})
    add("json_array_root", {"stdout_text": "[1, 2, 3]"})
    add("nan_confidence", {"stdout_text": j(_payload()).replace("0.95", "NaN")})
    add("infinity_rss", {"stdout_text": j(_payload()).replace("42.0", "Infinity")})
    add(
        "duplicate_json_key",
        {
            "stdout_text": '{"schema_version":1,"error_code":"corrupt_pdf","error_code":"vision_failed"}',
            "exit_code": 2,
        },
    )
    add(
        "malformed_json_exit2",
        {
            "stdout_text": f"NOT JSON {STDOUT_CANARY}",
            "stderr_text": STDERR_CANARY,
            "exit_code": 2,
        },
    )
    add(
        "escaped_lone_surrogate",
        {"stdout_text": j(_payload(pages=[_page(1, "embedded", "\ud800")]))},
    )

    # Unknown / malformed error envelopes
    add(
        "unknown_error_code_exit2",
        {
            "stdout_text": j(
                {"schema_version": 1, "error_code": f"leak_{STDOUT_CANARY}"}
            ),
            "stderr_text": STDERR_CANARY,
            "exit_code": 2,
        },
    )
    add(
        "child_emitting_ocr_worker_failed",
        {
            "stdout_text": j({"schema_version": 1, "error_code": "ocr_worker_failed"}),
            "exit_code": 2,
        },
    )
    add(
        "error_extra_field",
        {
            "stdout_text": j(
                {
                    "schema_version": 1,
                    "error_code": "corrupt_pdf",
                    "detail": STDOUT_CANARY,
                }
            ),
            "exit_code": 2,
        },
    )
    add(
        "error_missing_schema_version",
        {"stdout_text": j({"error_code": "corrupt_pdf"}), "exit_code": 2},
    )
    add(
        "error_payload_on_exit0",
        {"stdout_text": j({"schema_version": 1, "error_code": "corrupt_pdf"})},
    )

    # Missing & extra fields (all 9 top-level + all 5 per-page)
    for key in (
        "schema_version",
        "mime",
        "page_count",
        "pages",
        "text",
        "truncated",
        "elapsed_ms",
        "peak_rss_mb",
        "backend",
    ):
        p = _payload()
        del p[key]
        add(f"missing_top_{key}", {"stdout_text": j(p)})
    for key in ("page_number", "source", "text", "confidence", "elapsed_ms"):
        p = _payload()
        del p["pages"][0][key]
        add(f"missing_page_{key}", {"stdout_text": j(p)})
    add("extra_top_field", {"stdout_text": j({**_payload(), "extra": STDOUT_CANARY})})
    p_ep = _payload()
    p_ep["pages"][0]["box"] = [0, 0, 1, 1]
    add("extra_page_field", {"stdout_text": j(p_ep)})

    # Strict types, ranges & huge ints
    for name, obj in (
        ("bool_as_int_page_count", _payload(pages=[_page(1)], page_count=True)),
        ("bool_as_int_schema_ver", _payload(schema_version=True)),
        ("int_as_bool_truncated", _payload(truncated=0)),
        ("str_as_float_confidence", _payload(pages=[_page(1, confidence="1.0")])),
        ("float_as_int_page_num", _payload(pages=[_page(1.0)])),  # type: ignore[arg-type]
        ("conf_above_1", _payload(pages=[_page(1, confidence=1.01)])),
        ("conf_negative", _payload(pages=[_page(1, confidence=-0.01)])),
        ("elapsed_negative", _payload(elapsed_ms=-1.0)),
        ("elapsed_unbounded", _payload(elapsed_ms=999_999_999.0)),
        ("rss_above_cap", _payload(peak_rss_mb=99_999.0)),
        ("huge_int_elapsed", _payload(elapsed_ms=10**400)),
        ("huge_int_rss", _payload(peak_rss_mb=10**400)),
        ("huge_int_conf", _payload(pages=[_page(1, confidence=10**400)])),
        ("huge_int_page_ms", _payload(pages=[_page(1, elapsed_ms=10**400)])),
        ("page_count_zero", _payload(pages=[], page_count=0, text="")),
        ("pdf_source_fake_rejected", _payload(pages=[_page(1, "fake", "A")])),
        ("page_count_mismatch_untruncated", _payload(page_count=3, truncated=False)),
        ("truncated_pages_exceed_count", _payload(page_count=1, truncated=True)),
        (
            "truncated_pages_empty",
            _payload(pages=[], page_count=2, truncated=True, text=""),
        ),
        (
            "noncontiguous_page_numbers",
            _payload(
                pages=[_page(1, "embedded", "A"), _page(3, "vision", "B")], page_count=2
            ),
        ),
        ("joined_text_mismatch", _payload(text="SPOOFED TEXT")),
        ("unexpected_backend", _payload(backend="rogue")),
    ):
        add(name, {"stdout_text": j(obj)})

    add(
        "page_count_exceeds_max_pages",
        {"stdout_text": j(_payload(page_count=3, truncated=True))},
        max_pages=2,
    )
    over = "x" * (MAX_OUTPUT_CHARS + 1)
    add(
        "text_exceeds_max_output_chars",
        {"stdout_text": j(_payload(pages=[_page(1, "embedded", over)]))},
        max_stdout_bytes=4 * 1024 * 1024,
    )
    half = "y" * (MAX_OUTPUT_CHARS // 2)
    add(
        "joined_separator_exceeds_cap",
        {
            "stdout_text": j(
                _payload(pages=[_page(1, "embedded", half), _page(2, "embedded", half)])
            )
        },
        max_stdout_bytes=4 * 1024 * 1024,
    )

    # Image MIME / page-count / source consistency
    add(
        "mime_mismatch",
        {
            "stdout_text": j(
                _payload(mime="application/pdf", pages=[_page(1, "vision", "IMG")])
            )
        },
        mime="image/png",
    )
    add(
        "image_page_count_gt_1",
        {
            "stdout_text": j(
                _payload(
                    mime="image/png",
                    pages=[_page(1, "vision", "A"), _page(2, "vision", "B")],
                )
            )
        },
        mime="image/png",
    )
    add(
        "image_source_embedded",
        {
            "stdout_text": j(
                _payload(mime="image/png", pages=[_page(1, "embedded", "A")])
            )
        },
        mime="image/png",
    )

    # Nonzero exits & early broken pipe
    add(
        "exit1_traceback_broken_pipe",
        {
            "stderr_text": f"Traceback: {STDERR_CANARY}\n",
            "stdout_text": "",
            "exit_code": 1,
            "skip_stdin": True,
        },
        data=b"%PDF-1.7\n" + (b"0" * 512 * 1024),
    )
    add(
        "exit2_empty_stdout",
        {"stdout_text": "", "stderr_text": STDERR_CANARY, "exit_code": 2},
    )
    add("exit42_valid_json", {"stdout_text": j(_payload()), "exit_code": 42})
    return cases


_MUTATION_CASES = _protocol_mutation_cases()


@pytest.mark.parametrize(
    ("case_name", "spec", "opts"),
    _MUTATION_CASES,
    ids=[c[0] for c in _MUTATION_CASES],
)
def test_subprocess_protocol_mutations_fail_closed(
    tmp_path: Path, case_name: str, spec: dict[str, Any], opts: dict[str, Any]
) -> None:
    _ = case_name
    backend = _mutant_backend(
        tmp_path, mode="raw", spec=spec, max_stdout_bytes=opts["max_stdout_bytes"]
    )
    with pytest.raises(OCRError) as exc_info:
        backend.recognize(opts["data"], opts["mime"], max_pages=opts["max_pages"])
    _assert_fixed_ocr_error(exc_info.value, "ocr_worker_failed")


def test_subprocess_missing_executable_fails_closed(tmp_path: Path) -> None:
    backend = SubprocessOCRBackend(worker_command=(str(tmp_path / "missing-worker"),))
    with pytest.raises(OCRError) as exc_info:
        backend.recognize(b"%PDF-1.7\nsynth", "application/pdf")
    _assert_fixed_ocr_error(exc_info.value, "ocr_worker_failed")


def test_subprocess_oversized_stdout_kills_pgroup_and_grandchild(
    tmp_path: Path,
) -> None:
    pid_file, gc_file = tmp_path / "child.pid", tmp_path / "gc.pid"
    backend = _mutant_backend(
        tmp_path,
        mode="stdout_infinite",
        spec={"pid_file": str(pid_file), "grandchild_pid_file": str(gc_file)},
        max_stdout_bytes=64 * 1024,
    )
    started = time.monotonic()
    with pytest.raises(OCRError) as exc_info:
        backend.recognize(b"%PDF-1.7\nsynth", "application/pdf", timeout_seconds=4.0)
    _assert_fixed_ocr_error(exc_info.value, "ocr_worker_failed")
    assert time.monotonic() - started < 3.0
    assert _wait_pid_dead(int(pid_file.read_text(encoding="utf-8").strip()))
    assert _wait_pid_dead(int(gc_file.read_text(encoding="utf-8").strip()))


@pytest.mark.parametrize("exit_code", [0, 1])
def test_subprocess_oversized_stderr_is_fatal_and_kills_child(
    tmp_path: Path, exit_code: int
) -> None:
    pid_file = tmp_path / "child.pid"
    backend = _mutant_backend(
        tmp_path,
        mode="raw",
        spec={
            "pid_file": str(pid_file),
            "stderr_repeat_kb": 512,
            "stdout_text": json.dumps(_payload()),
            "exit_code": exit_code,
        },
        max_stderr_bytes=16 * 1024,
    )
    with pytest.raises(OCRError) as exc_info:
        backend.recognize(b"%PDF-1.7\nsynth", "application/pdf")
    _assert_fixed_ocr_error(exc_info.value, "ocr_worker_failed")
    assert _wait_pid_dead(int(pid_file.read_text(encoding="utf-8").strip()))


@pytest.mark.parametrize(
    "sig", [signal.SIGKILL, signal.SIGSEGV, signal.SIGABRT, signal.SIGTERM]
)
def test_subprocess_signal_death_kills_pgroup_and_grandchild(
    tmp_path: Path, sig: signal.Signals
) -> None:
    pid_file, gc_file = tmp_path / "child.pid", tmp_path / "gc.pid"
    backend = _mutant_backend(
        tmp_path,
        mode="signal",
        spec={
            "pid_file": str(pid_file),
            "grandchild_pid_file": str(gc_file),
            "signal": int(sig),
        },
    )
    with pytest.raises(OCRError) as exc_info:
        backend.recognize(b"%PDF-1.7\nsynth", "application/pdf")
    _assert_fixed_ocr_error(exc_info.value, "ocr_worker_failed")
    assert _wait_pid_dead(int(pid_file.read_text(encoding="utf-8").strip()))
    assert _wait_pid_dead(int(gc_file.read_text(encoding="utf-8").strip()))


def test_subprocess_malformed_protocol_kills_surviving_grandchild(
    tmp_path: Path,
) -> None:
    gc_file = tmp_path / "gc.pid"
    backend = _mutant_backend(
        tmp_path,
        mode="raw",
        spec={
            "grandchild_pid_file": str(gc_file),
            "stdout_text": '{"bad":1}',
            "exit_code": 0,
        },
    )
    with pytest.raises(OCRError) as exc_info:
        backend.recognize(b"%PDF-1.7\nsynth", "application/pdf")
    _assert_fixed_ocr_error(exc_info.value, "ocr_worker_failed")
    assert _wait_pid_dead(int(gc_file.read_text(encoding="utf-8").strip()))


def test_subprocess_timeout_ignores_sigterm_kills_pgroup_and_grandchild(
    tmp_path: Path,
) -> None:
    pid_file, gc_file = tmp_path / "child.pid", tmp_path / "gc.pid"
    backend = _mutant_backend(
        tmp_path,
        mode="timeout_grandchild",
        spec={"pid_file": str(pid_file), "grandchild_pid_file": str(gc_file)},
    )
    started = time.monotonic()
    with pytest.raises(OCRError) as exc_info:
        backend.recognize(b"%PDF-1.7\nsynth", "application/pdf", timeout_seconds=0.4)
    _assert_fixed_ocr_error(exc_info.value, "ocr_timeout")
    assert time.monotonic() - started < 2.5
    assert _wait_pid_dead(int(pid_file.read_text(encoding="utf-8").strip()))
    assert _wait_pid_dead(int(gc_file.read_text(encoding="utf-8").strip()))


# ---------------------------------------------------------------------------
# 3. Focused Darwin real Apple Vision / PDFKit / ImageIO tests (synthetic only)
# ---------------------------------------------------------------------------


def _draw_lines_darwin(
    ctx: Any, lines: list[str], *, x: float, y: float, step: float, size: float
) -> None:
    import AppKit
    import Foundation

    gc = AppKit.NSGraphicsContext.graphicsContextWithCGContext_flipped_(ctx, False)
    AppKit.NSGraphicsContext.saveGraphicsState()
    AppKit.NSGraphicsContext.setCurrentContext_(gc)
    attrs = {
        AppKit.NSFontAttributeName: AppKit.NSFont.fontWithName_size_("Helvetica", size),
        AppKit.NSForegroundColorAttributeName: AppKit.NSColor.blackColor(),
    }
    for line in lines:
        Foundation.NSAttributedString.alloc().initWithString_attributes_(
            line, attrs
        ).drawAtPoint_((x, y))
        y -= step
    AppKit.NSGraphicsContext.restoreGraphicsState()


def _render_bitmap_darwin(
    lines: list[str], *, width: int = 1100, height: int = 560, size: float = 34.0
) -> tuple[Any, bytearray]:
    import Quartz

    raw = bytearray(width * height * 4)
    cs = Quartz.CGColorSpaceCreateDeviceRGB()
    ctx = Quartz.CGBitmapContextCreate(
        raw, width, height, 8, width * 4, cs, Quartz.kCGImageAlphaPremultipliedLast
    )
    assert ctx is not None
    Quartz.CGContextSetRGBFillColor(ctx, 1.0, 1.0, 1.0, 1.0)
    Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, 0, width, height))
    _draw_lines_darwin(ctx, lines, x=60.0, y=height - 90.0, step=size * 1.65, size=size)
    img = Quartz.CGBitmapContextCreateImage(ctx)
    assert img is not None
    return img, raw


def _encode_image_darwin(lines: list[str], uti: str) -> bytes:
    import Foundation
    import objc
    import Quartz

    with objc.autorelease_pool():
        img, _ = _render_bitmap_darwin(lines)
        buf = Foundation.NSMutableData.data()
        dest = Quartz.CGImageDestinationCreateWithData(buf, uti, 1, None)
        assert dest is not None
        Quartz.CGImageDestinationAddImage(dest, img, None)
        assert Quartz.CGImageDestinationFinalize(dest)
        return bytes(buf)


def _encode_synthetic_webp_darwin(lines: list[str]) -> bytes:
    """Encode synthetic monochrome text bitmap as RFC 9649 VP8L lossless WebP."""
    import objc

    width, height = 1100, 420
    with objc.autorelease_pool():
        _, raw = _render_bitmap_darwin(lines, width=width, height=height)
    bits = nbits = 0
    out = bytearray()

    def put(val: int, count: int) -> None:
        nonlocal bits, nbits
        bits |= val << nbits
        nbits += count
        while nbits >= 8:
            out.append(bits & 0xFF)
            bits >>= 8
            nbits -= 8

    put(0, 3)  # no transforms, no color cache, single prefix group
    for _ in range(3):  # G, R, B: 2-symbol simple code {0, 255}
        for v, c in ((1, 1), (1, 1), (1, 1), (0, 8), (255, 8)):
            put(v, c)
    for v, c in ((1, 1), (0, 1), (1, 1), (255, 8), (1, 1), (0, 1), (0, 1), (0, 1)):
        put(v, c)  # Alpha={255}, Distance={0}
    for idx in range(0, len(raw), 4):
        put(0b111 if raw[idx] >= 128 else 0b000, 3)
    if nbits:
        out.append(bits & 0xFF)
    vp8l = b"\x2f" + struct.pack("<I", (width - 1) | ((height - 1) << 14)) + bytes(out)
    body = (
        b"WEBP"
        + b"VP8L"
        + struct.pack("<I", len(vp8l))
        + vp8l
        + (b"\x00" if len(vp8l) & 1 else b"")
    )
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _make_pdf_darwin(
    pages: list[tuple[str, list[str]]], *, password: str | None = None
) -> bytes:
    import Foundation
    import objc
    import Quartz

    with objc.autorelease_pool():
        buf = Foundation.NSMutableData.data()
        box = Quartz.CGRectMake(0, 0, 612, 792)
        ctx = Quartz.CGPDFContextCreate(
            Quartz.CGDataConsumerCreateWithCFData(buf), box, None
        )
        assert ctx is not None
        for kind, lines in pages:
            Quartz.CGPDFContextBeginPage(ctx, None)
            if kind == "embedded":
                Quartz.CGContextSetRGBFillColor(ctx, 1.0, 1.0, 1.0, 1.0)
                Quartz.CGContextFillRect(ctx, box)
                _draw_lines_darwin(ctx, lines, x=54.0, y=700.0, step=28.0, size=16.0)
            else:
                img, _ = _render_bitmap_darwin(lines, width=1240, height=1754)
                Quartz.CGContextDrawImage(ctx, box, img)
            Quartz.CGPDFContextEndPage(ctx)
        Quartz.CGPDFContextClose(ctx)
        raw = bytes(buf)
        if password is None:
            return raw
        doc = Quartz.PDFDocument.alloc().initWithData_(
            Foundation.NSData.dataWithBytes_length_(raw, len(raw))
        )
        assert doc is not None
        enc = doc.dataRepresentationWithOptions_(
            {
                Quartz.PDFDocumentUserPasswordOption: password,
                Quartz.PDFDocumentOwnerPasswordOption: password,
            }
        )
        assert enc is not None
        return bytes(enc)


def _make_bomb_png(width: int, height: int) -> bytes:
    def chunk(ctype: bytes, body: bytes) -> bytes:
        return (
            struct.pack(">I", len(body))
            + ctype
            + body
            + struct.pack(">I", zlib.crc32(ctype + body) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 1, 0, 0, 0, 0)
    row = b"\x00" + (b"\xff" * ((width + 7) // 8))
    comp = zlib.compressobj(level=6)
    idat = b"".join(comp.compress(row) for _ in range(height)) + comp.flush()
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )


@pytest.mark.skipif(
    sys.platform != "darwin", reason="Darwin Vision/PDFKit/ImageIO only"
)
def test_darwin_synthetic_images_and_no_temp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    iso_tmp = tmp_path / "iso-tmp"
    iso_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(iso_tmp))

    lines = [
        "SYNTHETIC PASSPORT NOTICE",
        "EXPIRY DATE: 2029-08-15",
        "REF: NM-SYNTH-2026-001",
    ]
    png_bytes = _encode_image_darwin(lines, "public.png")
    jpeg_bytes = _encode_image_darwin(lines, "public.jpeg")
    heic_bytes = _encode_image_darwin(lines, "public.heic")
    webp_bytes = _encode_synthetic_webp_darwin(lines)

    backend = default_ocr_backend()
    for mime, payload in (
        ("image/png", png_bytes),
        ("image/jpeg", jpeg_bytes),
        ("image/heic", heic_bytes),
        ("image/heif", heic_bytes),
        ("image/webp", webp_bytes),
    ):
        res = backend.recognize(payload, mime)
        assert res.mime == mime and res.backend == "pyobjc-subprocess"
        assert res.page_count == 1 and len(res.pages) == 1 and res.truncated is False
        assert res.pages[0].source == "vision" and 0.5 <= res.pages[0].confidence <= 1.0
        upper = res.text.upper()
        assert "SYNTHETIC PASSPORT NOTICE" in upper and "2029-08-15" in upper

    with pytest.raises(OCRError) as exc_mismatch:
        backend.recognize(png_bytes, "image/jpeg")
    _assert_fixed_ocr_error(exc_mismatch.value, "corrupt_image")
    assert [p for p in iso_tmp.rglob("*") if p.is_file()] == []


@pytest.mark.skipif(
    sys.platform != "darwin", reason="Darwin Vision/PDFKit/ImageIO only"
)
def test_darwin_embedded_scanned_and_mixed_pdfs_and_no_temp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    iso_tmp = tmp_path / "iso-tmp"
    iso_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(iso_tmp))

    lease = [
        "RESIDENTIAL LEASE AGREEMENT",
        "EXPIRY DATE: 2026-08-31",
        "PET CLAUSE: ONE INDOOR CAT PERMITTED",
    ]
    tax = [
        "ANNUAL TAX SUMMARY STATEMENT",
        "TAX YEAR: 2025",
        "RECEIPT TOTAL: 1450.00 CAD",
    ]
    backend = default_ocr_backend()

    for pages, expected_sources in (
        ([("embedded", lease), ("embedded", tax)], ["embedded", "embedded"]),
        ([("scanned", lease), ("scanned", tax)], ["vision", "vision"]),
        ([("embedded", lease), ("scanned", tax)], ["embedded", "vision"]),
    ):
        res = backend.recognize(_make_pdf_darwin(pages), "application/pdf")
        assert res.mime == "application/pdf" and res.backend == "pyobjc-subprocess"
        assert res.page_count == 2 and [p.page_number for p in res.pages] == [1, 2]
        assert [p.source for p in res.pages] == expected_sources
        assert res.text == "\n\n".join(p.text for p in res.pages if p.text)
        upper = res.text.upper()
        assert (
            "RESIDENTIAL LEASE AGREEMENT" in upper
            and "PET CLAUSE" in upper
            and "TAX YEAR: 2025" in upper
        )

    assert [p for p in iso_tmp.rglob("*") if p.is_file()] == []


@pytest.mark.skipif(
    sys.platform != "darwin", reason="Darwin Vision/PDFKit/ImageIO only"
)
def test_darwin_corrupt_password_bounds_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    iso_tmp = tmp_path / "iso-tmp"
    iso_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(iso_tmp))

    backend = default_ocr_backend()
    corrupt_pdf = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nTRUNCATED"
    locked_pdf = _make_pdf_darwin(
        [("embedded", ["SYNTHETIC LOCKED STATEMENT", "TAX YEAR: 2025"])],
        password="synthetic-test-password",
    )
    three_page_pdf = _make_pdf_darwin(
        [
            (
                "embedded",
                [f"SYNTHETIC PAGE {idx} STATEMENT WITH ADEQUATE EMBEDDED TEXT"],
            )
            for idx in range(1, 4)
        ]
    )
    bomb_png = _make_bomb_png(12_000, 12_000)

    for payload, mime, kwargs, expected in (
        (corrupt_pdf, "application/pdf", {}, "corrupt_pdf"),
        (b"NOT A VALID PNG", "image/png", {}, "corrupt_image"),
        (locked_pdf, "application/pdf", {}, "password_protected_pdf"),
        (three_page_pdf, "application/pdf", {"max_pages": 2}, "page_limit_exceeded"),
        (bomb_png, "image/png", {}, "image_dimensions_exceeded"),
    ):
        with pytest.raises(OCRError) as exc_info:
            backend.recognize(payload, mime, **kwargs)
        _assert_fixed_ocr_error(exc_info.value, expected)

    scanned_pdf = _make_pdf_darwin(
        [("scanned", ["SYNTHETIC TIMEOUT PAGE", "EXPIRY DATE: 2029-08-15"])] * 3
    )
    with pytest.raises(OCRError) as exc_to:
        backend.recognize(scanned_pdf, "application/pdf", timeout_seconds=0.05)
    _assert_fixed_ocr_error(exc_to.value, "ocr_timeout")
    assert [p for p in iso_tmp.rglob("*") if p.is_file()] == []
