"""Platform CLI seam for deploy-only `bin/nm media-init [--verify-only]`.

Invokes `python -I -m nm_svc_media.init_cli` as a bounded subprocess so
`nm_platform` never imports any `nm_svc_*` package while `services/media`
remains the single owner of `MountGuard` and layout initialization.
"""

from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from typing import TextIO

from nm_core.errors import SafeError

_HELPER_MODULE = "nm_svc_media.init_cli"
_REAL_POPEN = subprocess.Popen
_SCHEMA_VERSION = 1
_HELPER_TIMEOUT_SECONDS = 30.0
_ABORT_WAIT_SECONDS = 2.0
_MAX_STDOUT_BYTES = 16 * 1024
_MAX_STDERR_BYTES = 64 * 1024
_READ_CHUNK_BYTES = 4096

_ALLOWED_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PATH",
        "LC_ALL",
        "HOME",
        "NM_MEDIA_ROOT",
        "NM_MEDIA_VOLUME_UUID",
        "NM_MEDIA_RESERVE_BYTES",
        "NM_MEDIA_WARNING_BYTES",
        "NM_MEDIA_STABLE_SECONDS",
    }
)

ALLOWED_ERROR_CODES: frozenset[str] = frozenset(
    {
        "root_path_invalid",
        "volume_uuid_missing",
        "volume_uuid_invalid",
        "unsupported_platform",
        "parent_missing",
        "root_missing",
        "root_symlink",
        "root_not_directory",
        "root_inaccessible",
        "diskutil_unavailable",
        "volume_unmounted",
        "boot_volume",
        "volume_locked",
        "volume_read_only",
        "volume_uuid_unavailable",
        "volume_uuid_mismatch",
        "root_outside_mount",
        "device_mismatch",
        "layout_missing",
        "layout_symlink",
        "layout_not_directory",
        "layout_device_mismatch",
        "populated_unknown_layout",
    }
)

CLI_ERROR_MESSAGES: dict[str, str] = {
    "root_path_invalid": "configured NM_MEDIA_ROOT is invalid (must be an absolute normalized non-root path)",
    "volume_uuid_missing": "NM_MEDIA_VOLUME_UUID is required before initializing or verifying the media layout",
    "volume_uuid_invalid": "NM_MEDIA_VOLUME_UUID is not a valid canonical UUID",
    "unsupported_platform": "media volume verification is only supported on macOS",
    "parent_missing": "expected mounted parent directory for media root does not exist",
    "root_missing": "media root directory does not exist",
    "root_symlink": "refusing symlink component in media root path",
    "root_not_directory": "media root path component is not a directory",
    "root_inaccessible": "media root could not be inspected",
    "diskutil_unavailable": "volume identity could not be verified with diskutil",
    "volume_unmounted": "target media volume is not mounted",
    "boot_volume": "refusing to initialize or verify media layout on the boot volume",
    "volume_locked": "target media volume is locked",
    "volume_read_only": "target media volume is read-only",
    "volume_uuid_unavailable": "mounted volume did not report a valid VolumeUUID",
    "volume_uuid_mismatch": "mounted volume UUID does not match NM_MEDIA_VOLUME_UUID",
    "root_outside_mount": "configured media root is not beneath the reported volume mount point",
    "device_mismatch": "media root device does not match the verified mounted volume",
    "layout_missing": "one or more required media layout directories are missing",
    "layout_symlink": "refusing symlink inside required media layout directories",
    "layout_not_directory": "required media layout entry is not a directory",
    "layout_device_mismatch": "media layout child directory is on a different device than the media root",
    "populated_unknown_layout": "refusing populated media root containing unknown entries",
    "helper_timeout": "media-init helper timed out",
    "helper_failed": "media-init helper failed or returned an invalid response",
}


def _format_error(code: str) -> SafeError:
    detail = CLI_ERROR_MESSAGES.get(code, "media layout operation failed")
    return SafeError(f"media-init: {code}: {detail}")


def _helper_command(*, verify_only: bool) -> list[str]:
    cmd = [sys.executable, "-I", "-m", _HELPER_MODULE]
    if verify_only:
        cmd.append("--verify-only")
    return cmd


def _helper_env(environ: Mapping[str, str]) -> dict[str, str]:
    filtered = {k: v for k, v in environ.items() if k in _ALLOWED_ENV_KEYS}
    filtered.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    filtered.setdefault("LC_ALL", "C")
    return filtered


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


def _validate_success(
    obj: dict[str, object], *, verify_only: bool
) -> tuple[str, int] | None:
    if (
        obj.keys() != {"schema_version", "ok", "action", "created_count"}
        or type(obj["schema_version"]) is not int
        or obj["schema_version"] != _SCHEMA_VERSION
        or obj["ok"] is not True
    ):
        return None
    action = obj["action"]
    count = obj["created_count"]
    if (
        action not in ("initialized", "verified")
        or type(count) is not int
        or not (0 <= count <= 5)
    ):
        return None
    if verify_only and (action != "verified" or count != 0):
        return None
    return action, count


def _validate_error(obj: dict[str, object]) -> str | None:
    if (
        obj.keys() != {"schema_version", "ok", "error_code"}
        or type(obj["schema_version"]) is not int
        or obj["schema_version"] != _SCHEMA_VERSION
        or obj["ok"] is not False
    ):
        return None
    code = obj["error_code"]
    return code if type(code) is str and code in ALLOWED_ERROR_CODES else None


def _close_quietly(stream) -> None:
    if stream is None:
        return
    try:
        stream.close()
    except OSError, ValueError:
        pass


def _kill_process_group(process: subprocess.Popen[bytes]) -> None:
    if not (isinstance(process, _REAL_POPEN) and hasattr(os, "killpg")):
        return
    try:
        pgid = os.getpgid(process.pid)
        if pgid > 0 and pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


def _terminate_process(process: subprocess.Popen[bytes]) -> None:
    _kill_process_group(process)
    if process.returncode is None:
        try:
            process.kill()
        except OSError:
            pass


def _cleanup_process(process: subprocess.Popen[bytes], *, succeeded: bool) -> None:
    if not succeeded:
        _terminate_process(process)
    _close_quietly(process.stdout)
    _close_quietly(process.stderr)
    if process.returncode is None:
        try:
            process.wait(timeout=_ABORT_WAIT_SECONDS)
        except subprocess.TimeoutExpired, OSError:
            pass


def _read_pipe_chunk(
    key: selectors.SelectorKey,
    *,
    stderr_stream: object,
    stdout_buf: bytearray,
    stderr_bytes: int,
    pipes: selectors.BaseSelector,
) -> tuple[int, str | None]:
    try:
        chunk = os.read(key.fd, _READ_CHUNK_BYTES)
    except OSError:
        return stderr_bytes, "helper_failed"
    if not chunk:
        pipes.unregister(key.fileobj)
        return stderr_bytes, None
    if key.fileobj is stderr_stream:
        stderr_bytes += len(chunk)
        if stderr_bytes > _MAX_STDERR_BYTES:
            return stderr_bytes, "helper_failed"
        return stderr_bytes, None
    if len(stdout_buf) + len(chunk) > _MAX_STDOUT_BYTES:
        return stderr_bytes, "helper_failed"
    stdout_buf.extend(chunk)
    return stderr_bytes, None


def _drain_helper_pipes(
    process: subprocess.Popen[bytes], *, deadline: float
) -> tuple[bytes | None, str | None]:
    assert process.stdout is not None and process.stderr is not None
    stdout_buf = bytearray()
    stderr_bytes = 0
    with selectors.DefaultSelector() as pipes:
        pipes.register(process.stdout, selectors.EVENT_READ)
        pipes.register(process.stderr, selectors.EVENT_READ)
        while pipes.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, "helper_timeout"
            readable = pipes.select(remaining)
            if not readable:
                return None, "helper_timeout"
            for key, _ in readable:
                stderr_bytes, err = _read_pipe_chunk(
                    key,
                    stderr_stream=process.stderr,
                    stdout_buf=stdout_buf,
                    stderr_bytes=stderr_bytes,
                    pipes=pipes,
                )
                if err is not None:
                    return None, err
    return bytes(stdout_buf), None


def _wait_and_validate_response(
    process: subprocess.Popen[bytes],
    stdout_bytes: bytes,
    *,
    verify_only: bool,
    deadline: float,
) -> tuple[tuple[str, int] | None, str | None]:
    remaining = max(0.0, deadline - time.monotonic())
    try:
        returncode = process.wait(timeout=remaining)
    except subprocess.TimeoutExpired:
        return None, "helper_timeout"
    except OSError:
        return None, "helper_failed"

    parsed = _parse_strict_json_line(stdout_bytes)
    if parsed is None:
        return None, "helper_failed"
    if returncode == 0:
        validated = _validate_success(parsed, verify_only=verify_only)
        return (validated, None) if validated is not None else (None, "helper_failed")
    if returncode == 2:
        return None, _validate_error(parsed) or "helper_failed"
    return None, "helper_failed"


def run_command(
    *,
    verify_only: bool = False,
    environ: Mapping[str, str] | None = None,
    stdout: TextIO | None = None,
    timeout: float = _HELPER_TIMEOUT_SECONDS,
) -> int:
    """Execute deploy-only `bin/nm media-init [--verify-only]` via bounded helper."""
    env = os.environ if environ is None else environ
    out = sys.stdout if stdout is None else stdout
    deadline = time.monotonic() + timeout

    try:
        process = subprocess.Popen(
            _helper_command(verify_only=verify_only),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_helper_env(env),
            start_new_session=True,
        )
    except OSError:
        raise _format_error("helper_failed") from None

    result: tuple[str, int] | None = None
    error_code: str | None = None
    succeeded = False
    try:
        stdout_bytes, error_code = _drain_helper_pipes(process, deadline=deadline)
        if error_code is None and stdout_bytes is not None:
            result, error_code = _wait_and_validate_response(
                process, stdout_bytes, verify_only=verify_only, deadline=deadline
            )
            succeeded = error_code is None and result is not None
    finally:
        _cleanup_process(process, succeeded=succeeded)

    if error_code is not None or result is None:
        raise _format_error(error_code or "helper_failed")

    action, created_count = result
    if verify_only:
        out.write("media-init: verified media layout\n")
    elif action == "initialized":
        out.write(
            f"media-init: initialized media layout ({created_count} created, verified)\n"
        )
    else:
        out.write("media-init: verified media layout (already initialized)\n")
    return 0
