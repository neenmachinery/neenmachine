"""Subprocess CLI entry point owned by `services/documents` for vault key operations.

Invoked by `nm_platform.documents_key` as `python -I -m nm_svc_documents.key_cli`
so platform never imports any `nm_svc_*` package while `services/documents`
remains the single owner of Keychain, crypto, SQLite, and lifecycle logic.

Wire protocol v1 (single-line strict JSON on stdout; exit 0 ok, exit 2 domain error):
- `status <data_root>` -> `{"schema_version":1,"ok":true,"action":"status","lines":[...]}`
- `doctor <data_root>` -> `{"schema_version":1,"ok":true,"action":"doctor","checks":[...]}`
- `restore <data_root>` (one recovery line on stdin, never argv) ->
  `{"schema_version":1,"ok":true,"action":"restore","state":"..."}`
- `acknowledge-recovery <data_root>` ->
  `{"schema_version":1,"ok":true,"action":"acknowledge-recovery","state":"ready"}`
- `init <data_root>` (two-phase handshake so TTY write+flush completes before Keychain store):
  1. child -> parent: `{"schema_version":1,"stage":"deliver_recovery","recovery_key":"nm-doc-key-v1:..."}`
  2. parent -> child (stdin): `{"schema_version":1,"delivered":true}` (or false / EOF to abort)
  3. child -> parent: `{"schema_version":1,"ok":true,"action":"init"}`
- Any `KeyLifecycleError` -> exit 2 with `{"schema_version":1,"ok":false,"error_code":"..."}`.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TextIO

from nm_core.keychain import KeyLifecycleAdapter

from .errors import KeyLifecycleError
from .lifecycle import (
    acknowledge_vault_recovery,
    init_vault_key,
    inspect_vault,
    restore_vault_key,
)

SCHEMA_VERSION = 1
ALLOWED_ACTIONS = frozenset(
    {"status", "doctor", "init", "restore", "acknowledge-recovery"}
)
_MAX_STDIN_LINE_CHARS = 256
_MAX_ACK_LINE_CHARS = 128


def _reject_json_constant(_value: str) -> None:
    raise ValueError("non-finite JSON constant")


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _parse_json_line(raw: str) -> dict[str, object] | None:
    try:
        parsed = json.loads(
            raw,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except ValueError, RecursionError:
        return None
    return parsed if type(parsed) is dict else None


def _emit(out: TextIO, payload: dict[str, object]) -> None:
    encoded = json.dumps(payload, separators=(",", ":"), allow_nan=False) + "\n"
    written = out.write(encoded)
    if type(written) is not int or written != len(encoded):
        raise OSError("short write on protocol stdout")
    out.flush()


def _emit_best_effort(out: TextIO, payload: dict[str, object]) -> None:
    try:
        _emit(out, payload)
    except OSError, ValueError:
        pass


def _read_bounded_line(stream: TextIO, max_chars: int) -> str | None:
    try:
        raw = stream.readline(max_chars + 1)
    except OSError, ValueError:
        return None
    if not raw or len(raw) > max_chars:
        return None
    return raw.removesuffix("\n").removesuffix("\r")


def _db_path(data_root: Path) -> Path:
    return data_root / "documents" / "documents.db"


def _run_init_cli(
    adapter: KeyLifecycleAdapter | None,
    target_db: Path,
    stdin: TextIO,
    stdout: TextIO,
) -> int:
    def _deliver_via_handshake(recovery_value: str) -> None:
        _emit(
            stdout,
            {
                "schema_version": SCHEMA_VERSION,
                "stage": "deliver_recovery",
                "recovery_key": recovery_value,
            },
        )
        raw_ack = _read_bounded_line(stdin, _MAX_ACK_LINE_CHARS)
        if raw_ack is None:
            raise KeyLifecycleError("recovery_output_failed")
        ack = _parse_json_line(raw_ack)
        if (
            ack is None
            or ack.keys() != {"schema_version", "delivered"}
            or type(ack["schema_version"]) is not int
            or ack["schema_version"] != SCHEMA_VERSION
            or type(ack["delivered"]) is not bool
            or not ack["delivered"]
        ):
            raise KeyLifecycleError("recovery_output_failed")

    init_vault_key(_deliver_via_handshake, key_adapter=adapter, db_path=target_db)
    _emit(stdout, {"schema_version": SCHEMA_VERSION, "ok": True, "action": "init"})
    return 0


def _run_restore_cli(
    adapter: KeyLifecycleAdapter | None,
    target_db: Path,
    stdin: TextIO,
    stdout: TextIO,
) -> int:
    recovery_value = _read_bounded_line(stdin, _MAX_STDIN_LINE_CHARS)
    if recovery_value is None:
        raise KeyLifecycleError("invalid_recovery_key")
    diag = restore_vault_key(recovery_value, key_adapter=adapter, db_path=target_db)
    _emit(
        stdout,
        {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "action": "restore",
            "state": diag.state,
        },
    )
    return 0


def _run_action(
    action: str,
    target_db: Path,
    *,
    key_adapter: KeyLifecycleAdapter | None,
    stdin: TextIO,
    stdout: TextIO,
) -> int:
    if action == "status":
        diag = inspect_vault(key_adapter=key_adapter, db_path=target_db)
        _emit(
            stdout,
            {
                "schema_version": SCHEMA_VERSION,
                "ok": True,
                "action": "status",
                "lines": list(diag.status_lines()),
            },
        )
        return 0
    if action == "doctor":
        diag = inspect_vault(key_adapter=key_adapter, db_path=target_db)
        checks = [
            {
                "subject": subject,
                "good": good,
                "success": success,
                "failure": failure,
            }
            for subject, good, success, failure in diag.doctor_checks()
        ]
        _emit(
            stdout,
            {
                "schema_version": SCHEMA_VERSION,
                "ok": True,
                "action": "doctor",
                "checks": checks,
            },
        )
        return 0
    if action == "init":
        return _run_init_cli(key_adapter, target_db, stdin, stdout)
    if action == "restore":
        return _run_restore_cli(key_adapter, target_db, stdin, stdout)
    if action == "acknowledge-recovery":
        diag = acknowledge_vault_recovery(key_adapter=key_adapter, db_path=target_db)
        _emit(
            stdout,
            {
                "schema_version": SCHEMA_VERSION,
                "ok": True,
                "action": "acknowledge-recovery",
                "state": diag.state,
            },
        )
        return 0
    return 1


def run_cli(
    argv: list[str],
    *,
    key_adapter: KeyLifecycleAdapter | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    """Execute one documents key-lifecycle action with fixed JSON output."""
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    if len(argv) != 2:
        return 1
    action, raw_data_root = argv
    if action not in ALLOWED_ACTIONS or not raw_data_root or "\x00" in raw_data_root:
        return 1
    target_db = _db_path(Path(raw_data_root))
    error_code: str | None = None
    try:
        return _run_action(
            action,
            target_db,
            key_adapter=key_adapter,
            stdin=in_stream,
            stdout=out_stream,
        )
    except KeyLifecycleError as exc:
        error_code = exc.code
    except OSError, ValueError:
        return 1
    _emit_best_effort(
        out_stream,
        {
            "schema_version": SCHEMA_VERSION,
            "ok": False,
            "error_code": error_code,
        },
    )
    return 2


def main() -> int:
    return run_cli(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
