"""Platform CLI and doctor seam for the documents vault key lifecycle.

Invokes the `services/documents` helper (`python -I -m nm_svc_documents.key_cli`)
as a bounded subprocess so `nm_platform` never imports any `nm_svc_*` package
while `services/documents` remains the single owner of Keychain, crypto, SQLite,
and lifecycle logic.
"""

from __future__ import annotations

import getpass
import json
import os
import selectors
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from nm_core.errors import SafeError

_HELPER_MODULE = "nm_svc_documents.key_cli"
_REAL_POPEN = subprocess.Popen
_SCHEMA_VERSION = 1
_HELPER_TIMEOUT_SECONDS = 30.0
_ABORT_WAIT_SECONDS = 2.0
_MAX_STDIN_LINE_CHARS = 256
_MAX_STDOUT_BYTES = 16 * 1024
_MAX_STDERR_BYTES = 64 * 1024
_READ_CHUNK_BYTES = 4096

_RECOVERY_KEY_PREFIX = "nm-doc-key-v1:"
_RECOVERY_KEY_HEX_LEN = 64
_RECOVERY_KEY_LEN = len(_RECOVERY_KEY_PREFIX) + _RECOVERY_KEY_HEX_LEN
_LOWER_HEX = frozenset("0123456789abcdef")

ALLOWED_HELPER_ERROR_CODES: frozenset[str] = frozenset(
    {
        "invalid_recovery_key",
        "key_already_exists",
        "key_missing",
        "keychain_locked",
        "keychain_auth_failed",
        "keychain_missing",
        "keychain_error",
        "key_unavailable",
        "recovery_output_failed",
        "self_test_failed",
        "vault_already_initialized",
        "vault_corrupted",
        "terminal_required",
    }
)

CLI_ERROR_MESSAGES: dict[str, str] = {
    "invalid_recovery_key": (
        "invalid recovery key format (expected nm-doc-key-v1:<64 lowercase hex chars>)"
    ),
    "key_already_exists": (
        "vault master key already exists in Keychain; refusing to overwrite"
    ),
    "key_missing": (
        "vault master key is absent; run bin/nm documents-key init or restore first"
    ),
    "keychain_locked": "login Keychain is locked; unlock it and retry",
    "keychain_auth_failed": "Keychain denied access to the vault master key",
    "keychain_missing": "login Keychain file is missing",
    "keychain_error": "Keychain operation failed",
    "key_unavailable": "vault master key is unavailable on this platform",
    "recovery_output_failed": (
        "failed to write and flush the one-time recovery key to the terminal; "
        "no key was stored in Keychain"
    ),
    "self_test_failed": (
        "decrypt self-test failed; Keychain key does not match the vault database"
    ),
    "vault_already_initialized": (
        "vault database is already initialized; refusing to generate a new key "
        "(use bin/nm documents-key restore instead)"
    ),
    "vault_corrupted": "vault state is corrupted; refusing to modify vault state",
    "terminal_required": (
        "documents-key init requires an interactive terminal so the one-time "
        "recovery key is shown only to the operator"
    ),
    "helper_timeout": "documents key helper timed out",
    "helper_failed": "documents key helper failed or returned an invalid response",
}

_DIAGNOSTIC_STATES: frozenset[str] = frozenset(
    {
        "ready",
        "key_absent",
        "keychain_locked",
        "keychain_unavailable",
        "recovery_not_acknowledged",
        "self_test_failed",
    }
)

_STATUS_LINE_SPECS: tuple[tuple[str, frozenset[str]], ...] = (
    (
        "state: ",
        frozenset(
            {
                "ready",
                "key absent",
                "keychain locked",
                "keychain unavailable",
                "recovery not acknowledged",
                "self-test failure",
            }
        ),
    ),
    ("readiness: ", frozenset({"ready", "setup_required", "key_unavailable"})),
    (
        "key: ",
        frozenset({"present", "key absent", "keychain locked", "keychain unavailable"}),
    ),
    (
        "recovery: ",
        frozenset({"acknowledged", "recovery not acknowledged", "corrupted"}),
    ),
    (
        "self-test: ",
        frozenset(
            {
                "ok",
                "self-test failure",
                "recovery not acknowledged",
                "key absent",
                "keychain locked",
                "keychain unavailable",
            }
        ),
    ),
)

_DOCTOR_CHECK_SPECS: tuple[tuple[str, frozenset[str], frozenset[str]], ...] = (
    (
        "documents key",
        frozenset({"present"}),
        frozenset({"key absent", "keychain locked", "keychain unavailable"}),
    ),
    (
        "documents recovery",
        frozenset({"acknowledged"}),
        frozenset({"recovery not acknowledged", "corrupted"}),
    ),
    (
        "documents self-test",
        frozenset({"ok"}),
        frozenset(
            {
                "self-test failure",
                "recovery not acknowledged",
                "key absent",
                "keychain locked",
                "keychain unavailable",
            }
        ),
    ),
    (
        "documents vault",
        frozenset({"ready"}),
        frozenset(
            {
                "key absent",
                "keychain locked",
                "keychain unavailable",
                "recovery not acknowledged",
                "self-test failure",
            }
        ),
    ),
)

_FAIL_CLOSED_DOCTOR_CHECKS: tuple[tuple[str, bool, str, str], ...] = (
    ("documents key", False, "", "keychain unavailable"),
    ("documents recovery", False, "", "recovery not acknowledged"),
    ("documents self-test", False, "", "keychain unavailable"),
    ("documents vault", False, "", "keychain unavailable"),
)


def db_path(data_root: Path) -> Path:
    return data_root / "documents" / "documents.db"


def _format_lifecycle_error(code: str) -> SafeError:
    detail = CLI_ERROR_MESSAGES.get(code, "key lifecycle operation failed")
    return SafeError(f"documents-key: {code}: {detail}")


def _helper_command(action: str, data_root: Path) -> list[str]:
    return [sys.executable, "-I", "-m", _HELPER_MODULE, action, str(data_root)]


def _is_canonical_recovery_key(value: object) -> bool:
    if (
        type(value) is not str
        or len(value) != _RECOVERY_KEY_LEN
        or not value.startswith(_RECOVERY_KEY_PREFIX)
    ):
        return False
    suffix = value[len(_RECOVERY_KEY_PREFIX) :]
    return len(suffix) == _RECOVERY_KEY_HEX_LEN and all(
        ch in _LOWER_HEX for ch in suffix
    )


def _reject_json_constant(_value: str) -> None:
    raise ValueError("non-finite JSON constant")


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _parse_strict_json_line(raw: bytes) -> dict[str, object] | None:
    if raw.endswith(b"\n"):
        raw = raw[:-1]
    if not raw or b"\n" in raw or b"\r" in raw:
        return None
    try:
        text = raw.decode("utf-8", errors="strict")
        parsed = json.loads(
            text,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except UnicodeDecodeError, ValueError, RecursionError:
        return None
    return parsed if type(parsed) is dict else None


def _has_valid_schema(obj: dict[str, object]) -> bool:
    version = obj.get("schema_version")
    return type(version) is int and version == _SCHEMA_VERSION


def _validate_error_payload(obj: dict[str, object]) -> str | None:
    if (
        obj.keys() != {"schema_version", "ok", "error_code"}
        or not _has_valid_schema(obj)
        or obj["ok"] is not False
    ):
        return None
    code = obj["error_code"]
    return code if type(code) is str and code in ALLOWED_HELPER_ERROR_CODES else None


def _validate_status_payload(obj: dict[str, object]) -> tuple[str, ...] | None:
    if (
        obj.keys() != {"schema_version", "ok", "action", "lines"}
        or not _has_valid_schema(obj)
        or obj["ok"] is not True
        or obj["action"] != "status"
    ):
        return None
    lines = obj["lines"]
    if type(lines) is not list or len(lines) != len(_STATUS_LINE_SPECS):
        return None
    validated: list[str] = []
    for line, (prefix, allowed_values) in zip(lines, _STATUS_LINE_SPECS, strict=True):
        if type(line) is not str or not line.startswith(prefix):
            return None
        if line[len(prefix) :] not in allowed_values:
            return None
        validated.append(line)
    return tuple(validated)


def _validate_doctor_payload(
    obj: dict[str, object],
) -> tuple[tuple[str, bool, str, str], ...] | None:
    if (
        obj.keys() != {"schema_version", "ok", "action", "checks"}
        or not _has_valid_schema(obj)
        or obj["ok"] is not True
        or obj["action"] != "doctor"
    ):
        return None
    checks = obj["checks"]
    if type(checks) is not list or len(checks) != len(_DOCTOR_CHECK_SPECS):
        return None
    result: list[tuple[str, bool, str, str]] = []
    for item, (expected_subject, ok_vals, fail_vals) in zip(
        checks, _DOCTOR_CHECK_SPECS, strict=True
    ):
        if (
            type(item) is not dict
            or item.keys() != {"subject", "good", "success", "failure"}
            or item["subject"] != expected_subject
            or type(item["good"]) is not bool
            or type(item["success"]) is not str
            or type(item["failure"]) is not str
        ):
            return None
        good: bool = item["good"]
        success: str = item["success"]
        failure: str = item["failure"]
        if good and (success not in ok_vals or failure != ""):
            return None
        if not good and (success != "" or failure not in fail_vals):
            return None
        result.append((expected_subject, good, success, failure))
    return tuple(result)


def _validate_state_payload(obj: dict[str, object], expected_action: str) -> str | None:
    if (
        obj.keys() != {"schema_version", "ok", "action", "state"}
        or not _has_valid_schema(obj)
        or obj["ok"] is not True
        or obj["action"] != expected_action
    ):
        return None
    state = obj["state"]
    if type(state) is not str or state not in _DIAGNOSTIC_STATES:
        return None
    if expected_action == "acknowledge-recovery" and state != "ready":
        return None
    return state


def _validate_deliver_payload(obj: dict[str, object]) -> str | None:
    if (
        obj.keys() != {"schema_version", "stage", "recovery_key"}
        or not _has_valid_schema(obj)
        or obj["stage"] != "deliver_recovery"
    ):
        return None
    recovery_key = obj["recovery_key"]
    if not _is_canonical_recovery_key(recovery_key):
        return None
    return recovery_key  # type: ignore[return-value]


def _validate_init_done_payload(obj: dict[str, object]) -> bool:
    return (
        obj.keys() == {"schema_version", "ok", "action"}
        and _has_valid_schema(obj)
        and obj["ok"] is True
        and obj["action"] == "init"
    )


def _close_quietly(stream) -> None:
    if stream is None:
        return
    try:
        stream.close()
    except OSError, ValueError:
        pass


def _is_real_posix_popen(process: object) -> bool:
    return (
        isinstance(process, _REAL_POPEN)
        and hasattr(os, "waitid")
        and hasattr(os, "killpg")
    )


def _target_pgid(process: subprocess.Popen[bytes]) -> int | None:
    if not _is_real_posix_popen(process) or process.returncode is not None:
        return None
    pid = process.pid
    own_pgrp = os.getpgrp()
    if type(pid) is not int or pid <= 0 or pid in (os.getpid(), own_pgrp):
        return None
    try:
        actual_pgid = os.getpgid(pid)
    except OSError:
        # Direct helper may already be a zombie while descendants remain in PGID == pid.
        return pid
    if actual_pgid <= 0 or actual_pgid == own_pgrp:
        return None
    return actual_pgid


def _reap(process: subprocess.Popen[bytes]) -> None:
    if process.returncode is not None:
        return
    try:
        process.wait(timeout=_ABORT_WAIT_SECONDS)
    except subprocess.TimeoutExpired, OSError:
        pass


def _kill_and_reap(process: subprocess.Popen[bytes]) -> None:
    pgid = _target_pgid(process)
    if pgid is not None:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass
    if process.returncode is None:
        try:
            process.kill()
        except OSError:
            pass
    _close_quietly(process.stdout)
    _close_quietly(process.stderr)
    _reap(process)


def _cleanup_process(process: subprocess.Popen[bytes], *, succeeded: bool) -> None:
    _close_quietly(process.stdin)
    if succeeded:
        _close_quietly(process.stdout)
        _close_quietly(process.stderr)
        _reap(process)
    else:
        _kill_and_reap(process)


def _wait_exit_without_reap(
    process: subprocess.Popen[bytes], *, deadline: float
) -> tuple[int | None, str | None]:
    delay = 0.0005
    while True:
        try:
            info = os.waitid(
                os.P_PID,
                process.pid,
                os.WEXITED | os.WNOWAIT | os.WNOHANG,
            )
        except OSError:
            return None, "helper_failed"
        if info is not None:
            if info.si_code == os.CLD_EXITED:
                return info.si_status, None
            if info.si_code in (os.CLD_KILLED, os.CLD_DUMPED):
                return -info.si_status, None
            return None, "helper_failed"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, "helper_timeout"
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, 0.02)


def _spawn_helper(
    action: str, data_root: Path, *, use_stdin: bool
) -> subprocess.Popen[bytes] | None:
    try:
        return subprocess.Popen(
            _helper_command(action, data_root),
            stdin=subprocess.PIPE if use_stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError:
        return None


class _HelperSession:
    """Bounded non-blocking pipe session around one `key_cli` child process."""

    __slots__ = ("deadline", "pipes", "process", "stderr_bytes", "stdout_buf")

    def __init__(
        self,
        process: subprocess.Popen[bytes],
        pipes: selectors.BaseSelector,
        *,
        deadline: float,
    ) -> None:
        self.process = process
        self.pipes = pipes
        self.deadline = deadline
        self.stdout_buf = bytearray()
        self.stderr_bytes = 0

    def _read_ready_pipe(self, key: selectors.SelectorKey) -> str | None:
        is_stdout = key.fileobj is self.process.stdout
        try:
            chunk = os.read(key.fd, _READ_CHUNK_BYTES)
        except OSError:
            return "helper_failed"
        if not chunk:
            self.pipes.unregister(key.fileobj)
            return None
        if not is_stdout:
            self.stderr_bytes += len(chunk)
            return "helper_failed" if self.stderr_bytes > _MAX_STDERR_BYTES else None
        if len(self.stdout_buf) + len(chunk) > _MAX_STDOUT_BYTES:
            return "helper_failed"
        self.stdout_buf.extend(chunk)
        return None

    def pump(
        self, *, stop_on_newline: bool, deadline: float | None = None
    ) -> str | None:
        limit = self.deadline if deadline is None else deadline
        while self.pipes.get_map():
            if stop_on_newline and b"\n" in self.stdout_buf:
                return None
            remaining = limit - time.monotonic()
            if remaining <= 0:
                return "helper_timeout"
            readable = self.pipes.select(remaining)
            if not readable:
                return "helper_timeout"
            for key, _ in readable:
                err = self._read_ready_pipe(key)
                if err is not None:
                    return err
        return None

    def wait_exit(
        self, *, deadline: float | None = None
    ) -> tuple[int | None, str | None]:
        limit = self.deadline if deadline is None else deadline
        if _is_real_posix_popen(self.process):
            return _wait_exit_without_reap(self.process, deadline=limit)
        remaining = max(0.0, limit - time.monotonic())
        try:
            return self.process.wait(timeout=remaining), None
        except subprocess.TimeoutExpired:
            return None, "helper_timeout"
        except OSError:
            return None, "helper_failed"

    def write_stdin_and_close(self, data: bytes) -> bool:
        if self.process.stdin is None:
            return False
        ok = True
        try:
            self.process.stdin.write(data)
            self.process.stdin.flush()
        except OSError, ValueError:
            ok = False
        _close_quietly(self.process.stdin)
        return ok

    def drain_domain_error(self, domain_err: str) -> str:
        _close_quietly(self.process.stdin)
        drain_err = self.pump(stop_on_newline=False)
        if drain_err is not None or self.stdout_buf:
            return drain_err or "helper_failed"
        rc, wait_err = self.wait_exit()
        if wait_err is not None:
            return wait_err
        return domain_err if rc == 2 else "helper_failed"

    def abort_init(self) -> None:
        self.write_stdin_and_close(b'{"schema_version":1,"delivered":false}\n')
        abort_deadline = min(self.deadline, time.monotonic() + _ABORT_WAIT_SECONDS)
        self.pump(stop_on_newline=False, deadline=abort_deadline)
        self.wait_exit(deadline=abort_deadline)

    def finish_init_store(self) -> str | None:
        phase2_err = self.pump(stop_on_newline=False)
        if phase2_err is not None:
            return phase2_err
        rc, wait_err = self.wait_exit()
        if wait_err is not None:
            return wait_err
        parsed = _parse_strict_json_line(bytes(self.stdout_buf))
        if parsed is None:
            return "helper_failed"
        if rc == 0 and _validate_init_done_payload(parsed):
            return None
        if rc == 2:
            final_err = _validate_error_payload(parsed)
            if final_err is not None:
                return final_err
        return "helper_failed"


def _decode_simple_result[T](
    raw_stdout: bytes,
    returncode: int | None,
    validate: Callable[[dict[str, object]], T | None],
) -> tuple[T | None, str | None]:
    parsed = _parse_strict_json_line(raw_stdout)
    if parsed is None:
        return None, "helper_failed"
    if returncode == 0:
        validated = validate(parsed)
        return (validated, None) if validated is not None else (None, "helper_failed")
    if returncode == 2:
        domain_code = _validate_error_payload(parsed)
        if domain_code is not None:
            return None, domain_code
    return None, "helper_failed"


def _run_simple_helper[T](
    action: str,
    data_root: Path,
    *,
    validate: Callable[[dict[str, object]], T | None],
    stdin_bytes: bytes | None = None,
    timeout: float = _HELPER_TIMEOUT_SECONDS,
) -> T:
    deadline = time.monotonic() + timeout
    process = _spawn_helper(action, data_root, use_stdin=stdin_bytes is not None)
    if process is None:
        raise _format_lifecycle_error("helper_failed")

    error_code: str | None = None
    result: T | None = None
    succeeded = False
    try:
        with selectors.DefaultSelector() as pipes:
            session = _HelperSession(process, pipes, deadline=deadline)
            if stdin_bytes is not None:
                # Restore payloads are <= 257 bytes (below OS pipe buffer);
                # ignore early BrokenPipeError so child error JSON still reads.
                session.write_stdin_and_close(stdin_bytes)
            assert process.stdout is not None and process.stderr is not None
            pipes.register(process.stdout, selectors.EVENT_READ)
            pipes.register(process.stderr, selectors.EVENT_READ)
            error_code = session.pump(stop_on_newline=False)
            if error_code is None:
                returncode, error_code = session.wait_exit()
                if error_code is None:
                    result, error_code = _decode_simple_result(
                        bytes(session.stdout_buf), returncode, validate
                    )
                    succeeded = error_code is None
    finally:
        _cleanup_process(process, succeeded=succeeded)

    if error_code is not None or result is None:
        raise _format_lifecycle_error(error_code or "helper_failed")
    return result


def _is_tty(stream: TextIO) -> bool:
    try:
        return bool(stream.isatty())
    except OSError, ValueError:
        return False


def _write_and_flush(out: TextIO, text: str) -> bool:
    try:
        written = out.write(text)
        if type(written) is not int or written != len(text):
            return False
        out.flush()
        return True
    except OSError, ValueError:
        return False


def _complete_init_handshake(session: _HelperSession, out: TextIO) -> str | None:
    error_code = session.pump(stop_on_newline=True)
    if error_code is not None:
        return error_code

    line1, sep, remainder = bytes(session.stdout_buf).partition(b"\n")
    session.stdout_buf.clear()
    session.stdout_buf.extend(remainder)
    parsed1 = _parse_strict_json_line(line1) if sep else None
    if parsed1 is None:
        return "helper_failed"

    domain_err = _validate_error_payload(parsed1)
    if domain_err is not None:
        return session.drain_domain_error(domain_err)

    recovery_key = _validate_deliver_payload(parsed1)
    if recovery_key is None or session.stdout_buf:
        return "helper_failed"

    delivered = _write_and_flush(
        out,
        "documents-key: one-time vault recovery key "
        "(shown once, never logged, and never backed up; "
        "active only if Keychain creation succeeds):\n"
        f"{recovery_key}\n",
    )
    if not delivered:
        session.abort_init()
        return "recovery_output_failed"
    if not session.write_stdin_and_close(b'{"schema_version":1,"delivered":true}\n'):
        return "helper_failed"
    return session.finish_init_store()


def read_recovery_input(
    *,
    stdin: TextIO | None = None,
    getpass_fn: Callable[[str], str] | None = None,
) -> str:
    """Read one recovery key from a hidden TTY prompt or one bounded stdin line."""
    stream = sys.stdin if stdin is None else stdin
    if stream.isatty():
        prompt = getpass.getpass if getpass_fn is None else getpass_fn
        try:
            return prompt("documents recovery key (hidden): ")
        except EOFError:
            return ""
    raw = stream.readline(_MAX_STDIN_LINE_CHARS + 1)
    if len(raw) > _MAX_STDIN_LINE_CHARS:
        raise _format_lifecycle_error("invalid_recovery_key")
    return raw.removesuffix("\n").removesuffix("\r")


def _encode_restore_stdin(recovery_value: str) -> bytes:
    if (
        type(recovery_value) is not str
        or len(recovery_value) > _MAX_STDIN_LINE_CHARS
        or "\n" in recovery_value
        or "\r" in recovery_value
    ):
        raise _format_lifecycle_error("invalid_recovery_key")
    encoded: bytes | None = None
    try:
        encoded = (recovery_value + "\n").encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        encoded = None
    if encoded is None:
        raise _format_lifecycle_error("invalid_recovery_key")
    return encoded


def _run_status(data_root: Path, out: TextIO, *, timeout: float) -> int:
    lines = _run_simple_helper(
        "status", data_root, validate=_validate_status_payload, timeout=timeout
    )
    out.writelines(f"documents-key {line}\n" for line in lines)
    return 0


def _run_init(data_root: Path, out: TextIO, *, timeout: float) -> int:
    if not _is_tty(out):
        raise _format_lifecycle_error("terminal_required")

    deadline = time.monotonic() + timeout
    process = _spawn_helper("init", data_root, use_stdin=True)
    if process is None:
        raise _format_lifecycle_error("helper_failed")

    error_code: str | None = None
    succeeded = False
    try:
        with selectors.DefaultSelector() as pipes:
            session = _HelperSession(process, pipes, deadline=deadline)
            assert process.stdout is not None and process.stderr is not None
            pipes.register(process.stdout, selectors.EVENT_READ)
            pipes.register(process.stderr, selectors.EVENT_READ)
            error_code = _complete_init_handshake(session, out)
            succeeded = error_code is None
    finally:
        _cleanup_process(process, succeeded=succeeded)

    if error_code is not None:
        raise _format_lifecycle_error(error_code)

    # Recovery value was already flushed and the Keychain item was created.
    _write_and_flush(
        out,
        "documents-key: stored new vault master key in Keychain.\n"
        "Intake remains disabled until you save this value offline and run:\n"
        "  bin/nm documents-key acknowledge-recovery\n",
    )
    return 0


def _run_restore(
    data_root: Path,
    out: TextIO,
    *,
    stdin: TextIO | None,
    getpass_fn: Callable[[str], str] | None,
    timeout: float,
) -> int:
    recovery_value = read_recovery_input(stdin=stdin, getpass_fn=getpass_fn)
    stdin_bytes = _encode_restore_stdin(recovery_value)
    state = _run_simple_helper(
        "restore",
        data_root,
        validate=lambda payload: _validate_state_payload(payload, "restore"),
        stdin_bytes=stdin_bytes,
        timeout=timeout,
    )
    if state == "ready":
        out.write(
            "documents-key: restored vault master key into Keychain; "
            "decrypt self-test verified; vault is ready "
            "(run bin/nm up documents if the service is already running)\n"
        )
    else:
        out.write(
            "documents-key: restored vault master key into Keychain; "
            "intake remains disabled until recovery confirmation is recorded "
            "with bin/nm documents-key acknowledge-recovery "
            "(or an acknowledged documents.db backup is restored)\n"
        )
    return 0


def _run_acknowledge(data_root: Path, out: TextIO, *, timeout: float) -> int:
    _run_simple_helper(
        "acknowledge-recovery",
        data_root,
        validate=lambda payload: _validate_state_payload(
            payload, "acknowledge-recovery"
        ),
        timeout=timeout,
    )
    out.write(
        "documents-key: recorded operator confirmation that the offline "
        "recovery key was saved (state only, not proof of an offline copy); "
        "decrypt self-test verified; vault readiness enabled "
        "(run bin/nm up documents if the service is already running)\n"
    )
    return 0


def run_command(
    action: str,
    data_root: Path,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    getpass_fn: Callable[[str], str] | None = None,
    timeout: float = _HELPER_TIMEOUT_SECONDS,
) -> int:
    """Execute one `bin/nm documents-key <action>` subcommand."""
    out = sys.stdout if stdout is None else stdout
    if action == "status":
        return _run_status(data_root, out, timeout=timeout)
    if action == "init":
        return _run_init(data_root, out, timeout=timeout)
    if action == "restore":
        return _run_restore(
            data_root, out, stdin=stdin, getpass_fn=getpass_fn, timeout=timeout
        )
    if action == "acknowledge-recovery":
        return _run_acknowledge(data_root, out, timeout=timeout)
    raise ValueError(f"unknown documents-key action: {action!r}")


def doctor_checks(
    data_root: Path, *, timeout: float = _HELPER_TIMEOUT_SECONDS
) -> tuple[tuple[str, bool, str, str], ...]:
    """Return metadata-only `(subject, good, success, failure)` checks for `doctor`."""
    try:
        return _run_simple_helper(
            "doctor", data_root, validate=_validate_doctor_payload, timeout=timeout
        )
    except OSError, ValueError, RuntimeError, SafeError:
        return _FAIL_CLOSED_DOCTOR_CHECKS
