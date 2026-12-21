"""Platform CLI and doctor seam for the documents vault key lifecycle.

Delegates all Keychain, crypto, and SQLite ownership to `nm_svc_documents` so
there is one Security.framework module and zero duplicated vault logic.
"""

from __future__ import annotations

import getpass
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from nm_core.errors import SafeError

_MAX_STDIN_LINE_CHARS = 256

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
}


def db_path(data_root: Path) -> Path:
    return data_root / "documents" / "documents.db"


def _default_adapter():
    from nm_svc_documents.keychain import default_key_adapter

    return default_key_adapter()


def _format_lifecycle_error(code: str) -> SafeError:
    detail = CLI_ERROR_MESSAGES.get(code, "key lifecycle operation failed")
    return SafeError(f"documents-key: {code}: {detail}")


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
        from nm_svc_documents.errors import KeyLifecycleError

        raise KeyLifecycleError("invalid_recovery_key")
    return raw.removesuffix("\n").removesuffix("\r")


def _run_status(adapter, target_db: Path, out: TextIO) -> int:
    from nm_svc_documents.lifecycle import inspect_vault

    diag = inspect_vault(key_adapter=adapter, db_path=target_db)
    out.writelines(f"documents-key {line}\n" for line in diag.status_lines())
    return 0


def _is_tty(stream: TextIO) -> bool:
    try:
        return bool(stream.isatty())
    except OSError, ValueError:
        return False


def _write_and_flush(out: TextIO, text: str) -> None:
    from nm_svc_documents.errors import KeyLifecycleError

    failed = False
    try:
        written = out.write(text)
        if type(written) is not int or written != len(text):
            failed = True
        else:
            out.flush()
    except OSError, ValueError:
        failed = True
    if failed:
        raise KeyLifecycleError("recovery_output_failed")


def _run_init(adapter, target_db: Path, out: TextIO) -> int:
    from nm_svc_documents.errors import KeyLifecycleError
    from nm_svc_documents.lifecycle import init_vault_key

    if not _is_tty(out):
        raise KeyLifecycleError("terminal_required")

    def _deliver_recovery(recovery_value: str) -> None:
        _write_and_flush(
            out,
            "documents-key: one-time vault recovery key "
            "(shown once, never logged, and never backed up; "
            "active only if Keychain creation succeeds):\n"
            f"{recovery_value}\n",
        )

    init_vault_key(_deliver_recovery, key_adapter=adapter, db_path=target_db)
    try:
        _write_and_flush(
            out,
            "documents-key: stored new vault master key in Keychain.\n"
            "Intake remains disabled until you save this value offline and run:\n"
            "  bin/nm documents-key acknowledge-recovery\n",
        )
    except KeyLifecycleError:
        # Recovery value was already flushed and the Keychain item was created.
        pass
    return 0


def _run_restore(
    adapter,
    target_db: Path,
    out: TextIO,
    *,
    stdin: TextIO | None,
    getpass_fn: Callable[[str], str] | None,
) -> int:
    from nm_svc_documents.lifecycle import restore_vault_key

    recovery_value = read_recovery_input(stdin=stdin, getpass_fn=getpass_fn)
    diag = restore_vault_key(recovery_value, key_adapter=adapter, db_path=target_db)
    if diag.state == "ready":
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


def _run_acknowledge(adapter, target_db: Path, out: TextIO) -> int:
    from nm_svc_documents.lifecycle import acknowledge_vault_recovery

    acknowledge_vault_recovery(key_adapter=adapter, db_path=target_db)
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
    adapter=None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    getpass_fn: Callable[[str], str] | None = None,
) -> int:
    """Execute one `bin/nm documents-key <action>` subcommand."""
    from nm_svc_documents.errors import KeyLifecycleError

    out = sys.stdout if stdout is None else stdout
    resolved_adapter = _default_adapter() if adapter is None else adapter
    target_db = db_path(data_root)
    error_code: str | None = None
    try:
        if action == "status":
            return _run_status(resolved_adapter, target_db, out)
        if action == "init":
            return _run_init(resolved_adapter, target_db, out)
        if action == "restore":
            return _run_restore(
                resolved_adapter,
                target_db,
                out,
                stdin=stdin,
                getpass_fn=getpass_fn,
            )
        if action == "acknowledge-recovery":
            return _run_acknowledge(resolved_adapter, target_db, out)
        raise ValueError(f"unknown documents-key action: {action!r}")
    except KeyLifecycleError as exc:
        error_code = exc.code
    raise _format_lifecycle_error(error_code)


def doctor_checks(
    data_root: Path, *, adapter=None
) -> tuple[tuple[str, bool, str, str], ...]:
    """Return metadata-only `(subject, good, success, failure)` checks for `doctor`."""
    try:
        from nm_svc_documents.lifecycle import inspect_vault

        resolved_adapter = _default_adapter() if adapter is None else adapter
        diag = inspect_vault(key_adapter=resolved_adapter, db_path=db_path(data_root))
        return diag.doctor_checks()
    except ImportError, OSError, ValueError, RuntimeError, SafeError, sqlite3.Error:
        return (
            ("documents key", False, "", "keychain unavailable"),
            ("documents recovery", False, "", "recovery not acknowledged"),
            ("documents self-test", False, "", "keychain unavailable"),
            ("documents vault", False, "", "keychain unavailable"),
        )
