"""Operator key lifecycle and metadata-only vault diagnostics for NM-268 S1b.

Owns init, restore, recovery acknowledgement, and read-only status/doctor
evaluation while delegating all Keychain access to `keychain.py`, crypto to
`vault.py`, and SQLite storage to `store.py`.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from nm_core.keychain import (
    KeyLifecycleAdapter,
    KeyPresenceStatus,
    KeyStatus,
    KeyWriteStatus,
)

from .errors import KeyLifecycleError, VaultCorruptionError, VaultNotReadyError
from .keychain import (
    default_key_adapter,
    encode_recovery_key,
    generate_master_key,
    parse_recovery_key,
)
from .keys import Readiness
from .store import (
    DbVaultState,
    DocumentStore,
    default_db_path,
    inspect_db_state,
)
from .vault import SealedBlob, VaultCipher

_LOG = logging.getLogger("nm_core.documents")

VaultDiagnosticState = Literal[
    "ready",
    "key_absent",
    "keychain_locked",
    "keychain_unavailable",
    "recovery_not_acknowledged",
    "self_test_failed",
]
SelfTestState = Literal["ok", "failed", "pending", "not_run", "unavailable"]

_KEY_STATE_LABELS: dict[VaultDiagnosticState, str] = {
    "ready": "ready",
    "key_absent": "key absent",
    "keychain_locked": "keychain locked",
    "keychain_unavailable": "keychain unavailable",
    "recovery_not_acknowledged": "recovery not acknowledged",
    "self_test_failed": "self-test failure",
}

_WRITE_ERROR_MAP: dict[KeyWriteStatus, str] = {
    "already_exists": "key_already_exists",
    "keychain_locked": "keychain_locked",
    "keychain_auth_failed": "keychain_auth_failed",
    "keychain_missing": "keychain_missing",
    "keychain_error": "keychain_error",
    "key_unavailable": "key_unavailable",
}


@dataclass(frozen=True, slots=True)
class VaultDiagnostics:
    """Metadata-only vault key and readiness state (never carries key bytes or ids)."""

    state: VaultDiagnosticState
    readiness: Readiness
    key_presence: KeyPresenceStatus
    key_status: KeyStatus
    recovery_acknowledged: bool
    db_corrupted: bool
    self_test: SelfTestState

    def key_check_result(self) -> tuple[bool, str, str]:
        if self.key_status == "ok":
            return True, "present", ""
        if self.key_status == "key_missing":
            return False, "", "key absent"
        if self.key_status == "keychain_locked":
            return False, "", "keychain locked"
        return False, "", "keychain unavailable"

    def recovery_check_result(self) -> tuple[bool, str, str]:
        if self.db_corrupted:
            return False, "", "corrupted"
        if self.recovery_acknowledged:
            return True, "acknowledged", ""
        return False, "", "recovery not acknowledged"

    def self_test_check_result(self) -> tuple[bool, str, str]:
        if self.self_test == "ok":
            return True, "ok", ""
        if self.self_test == "failed":
            return False, "", "self-test failure"
        if self.self_test == "pending":
            return False, "", "recovery not acknowledged"
        if self.key_status == "key_missing":
            return False, "", "key absent"
        if self.key_status == "keychain_locked":
            return False, "", "keychain locked"
        return False, "", "keychain unavailable"

    def doctor_checks(self) -> tuple[tuple[str, bool, str, str], ...]:
        key_good, key_ok, key_fail = self.key_check_result()
        rec_good, rec_ok, rec_fail = self.recovery_check_result()
        st_good, st_ok, st_fail = self.self_test_check_result()
        vault_good = self.state == "ready"
        return (
            ("documents key", key_good, key_ok, key_fail),
            ("documents recovery", rec_good, rec_ok, rec_fail),
            ("documents self-test", st_good, st_ok, st_fail),
            (
                "documents vault",
                vault_good,
                "ready" if vault_good else "",
                "" if vault_good else _KEY_STATE_LABELS[self.state],
            ),
        )

    def status_lines(self) -> tuple[str, ...]:
        key_good, key_ok, key_fail = self.key_check_result()
        rec_good, rec_ok, rec_fail = self.recovery_check_result()
        st_good, st_ok, st_fail = self.self_test_check_result()
        return (
            f"state: {_KEY_STATE_LABELS[self.state]}",
            f"readiness: {self.readiness}",
            f"key: {key_ok if key_good else key_fail}",
            f"recovery: {rec_ok if rec_good else rec_fail}",
            f"self-test: {st_ok if st_good else st_fail}",
        )


def _resolve_adapter(adapter: KeyLifecycleAdapter | None) -> KeyLifecycleAdapter:
    return adapter if adapter is not None else default_key_adapter()


def _resolve_db_path(db_path: Path | None) -> Path:
    return db_path if db_path is not None else default_db_path()


def _verify_self_test_blob(master_key: bytes, blob: SealedBlob) -> bool:
    try:
        VaultCipher(master_key).verify_self_test(blob)
    except VaultCorruptionError:
        return False
    return True


def _verify_ephemeral_self_test(master_key: bytes) -> bool:
    try:
        cipher = VaultCipher(master_key)
        cipher.verify_self_test(cipher.seal_self_test())
    except VaultCorruptionError:
        return False
    return True


def _diagnostics_without_key(
    presence: KeyPresenceStatus, db_state: DbVaultState
) -> VaultDiagnostics:
    if presence == "key_missing":
        readiness: Readiness = (
            "key_unavailable"
            if db_state.recovery_acknowledged or db_state.corrupted
            else "setup_required"
        )
        return VaultDiagnostics(
            state="key_absent",
            readiness=readiness,
            key_presence="key_missing",
            key_status="key_missing",
            recovery_acknowledged=db_state.recovery_acknowledged,
            db_corrupted=db_state.corrupted,
            self_test="failed" if db_state.corrupted else "not_run",
        )
    key_status: KeyStatus = (
        presence  # keychain_missing / keychain_error / key_unavailable
    )
    return VaultDiagnostics(
        state="keychain_unavailable",
        readiness="key_unavailable",
        key_presence=presence,
        key_status=key_status,
        recovery_acknowledged=db_state.recovery_acknowledged,
        db_corrupted=db_state.corrupted,
        self_test="unavailable",
    )


def _diagnostics_with_loaded_key(
    master_key: bytes, db_state: DbVaultState
) -> VaultDiagnostics:
    if db_state.corrupted:
        return VaultDiagnostics(
            state="self_test_failed",
            readiness="key_unavailable",
            key_presence="present",
            key_status="ok",
            recovery_acknowledged=False,
            db_corrupted=True,
            self_test="failed",
        )
    if not db_state.recovery_acknowledged or db_state.self_test is None:
        if not _verify_ephemeral_self_test(master_key):
            return VaultDiagnostics(
                state="self_test_failed",
                readiness="key_unavailable",
                key_presence="present",
                key_status="ok",
                recovery_acknowledged=False,
                db_corrupted=False,
                self_test="failed",
            )
        return VaultDiagnostics(
            state="recovery_not_acknowledged",
            readiness="setup_required",
            key_presence="present",
            key_status="ok",
            recovery_acknowledged=False,
            db_corrupted=False,
            self_test="pending",
        )
    if not _verify_self_test_blob(master_key, db_state.self_test):
        return VaultDiagnostics(
            state="self_test_failed",
            readiness="key_unavailable",
            key_presence="present",
            key_status="ok",
            recovery_acknowledged=True,
            db_corrupted=False,
            self_test="failed",
        )
    return VaultDiagnostics(
        state="ready",
        readiness="ready",
        key_presence="present",
        key_status="ok",
        recovery_acknowledged=True,
        db_corrupted=False,
        self_test="ok",
    )


def inspect_vault(
    *,
    key_adapter: KeyLifecycleAdapter | None = None,
    db_path: Path | None = None,
) -> VaultDiagnostics:
    """Read-only metadata inspection for `bin/nm documents-key status` and `doctor`."""
    adapter = _resolve_adapter(key_adapter)
    resolved_db = _resolve_db_path(db_path)
    presence = adapter.check_presence()
    db_state = inspect_db_state(resolved_db)
    if presence != "present":
        return _diagnostics_without_key(presence, db_state)

    loaded = adapter.load_master_key()
    if loaded.status == "key_missing":
        return _diagnostics_without_key("key_missing", db_state)
    if loaded.status != "ok" or loaded.master_key is None:
        state: VaultDiagnosticState = (
            "keychain_locked"
            if loaded.status == "keychain_locked"
            else "keychain_unavailable"
        )
        return VaultDiagnostics(
            state=state,
            readiness="key_unavailable",
            key_presence="present",
            key_status=loaded.status,
            recovery_acknowledged=db_state.recovery_acknowledged,
            db_corrupted=db_state.corrupted,
            self_test="unavailable",
        )
    return _diagnostics_with_loaded_key(loaded.master_key, db_state)


def _check_write_preconditions(adapter: KeyLifecycleAdapter) -> None:
    presence = adapter.check_presence()
    if presence == "present":
        raise KeyLifecycleError("key_already_exists")
    if presence != "key_missing":
        raise KeyLifecycleError(presence)


def _store_or_raise(adapter: KeyLifecycleAdapter, master_key: bytes) -> None:
    status = adapter.store_master_key(master_key)
    if status == "ok":
        return
    raise KeyLifecycleError(_WRITE_ERROR_MAP.get(status, "keychain_error"))


def init_vault_key(
    deliver_recovery: Callable[[str], object],
    *,
    key_adapter: KeyLifecycleAdapter | None = None,
    db_path: Path | None = None,
) -> None:
    """Validate preconditions, generate a 256-bit key, deliver recovery text, then store.

    Invokes `deliver_recovery(recovery_value)` (which must write and flush the
    one-time recovery value) before creating the Keychain item, so an output
    failure retains no key and retries can succeed. If final Keychain creation
    fails (including an atomic duplicate race), the delivered value is inert and
    no vault state changes. Leaves `documents.db` unacknowledged so intake
    remains disabled until `acknowledge_vault_recovery` runs.
    """
    if not callable(deliver_recovery):
        raise TypeError("deliver_recovery must be callable")
    adapter = _resolve_adapter(key_adapter)
    resolved_db = _resolve_db_path(db_path)
    _check_write_preconditions(adapter)
    db_state = inspect_db_state(resolved_db)
    if db_state.corrupted:
        raise KeyLifecycleError("vault_corrupted")
    if db_state.recovery_acknowledged or db_state.has_documents:
        raise KeyLifecycleError("vault_already_initialized")

    master_key = generate_master_key()
    recovery_value = encode_recovery_key(master_key)
    delivery_error_code: str | None = None
    try:
        deliver_recovery(recovery_value)
    except KeyLifecycleError as exc:
        delivery_error_code = exc.code
    except OSError, ValueError, EOFError:
        delivery_error_code = "recovery_output_failed"
    if delivery_error_code is not None:
        raise KeyLifecycleError(delivery_error_code)

    _store_or_raise(adapter, master_key)
    _LOG.info("documents: key initialized; recovery acknowledgement pending")


def restore_vault_key(
    recovery_value: str,
    *,
    key_adapter: KeyLifecycleAdapter | None = None,
    db_path: Path | None = None,
) -> VaultDiagnostics:
    """Validate recovery text and store key in Keychain without overwrite or partial state."""
    master_key = parse_recovery_key(recovery_value)
    adapter = _resolve_adapter(key_adapter)
    resolved_db = _resolve_db_path(db_path)
    _check_write_preconditions(adapter)

    db_state = inspect_db_state(resolved_db)
    if db_state.corrupted:
        raise KeyLifecycleError("vault_corrupted")
    if db_state.recovery_acknowledged and (
        db_state.self_test is None
        or not _verify_self_test_blob(master_key, db_state.self_test)
    ):
        raise KeyLifecycleError("self_test_failed")

    _store_or_raise(adapter, master_key)
    _LOG.info("documents: key restored to Keychain")
    return inspect_vault(key_adapter=adapter, db_path=resolved_db)


def acknowledge_vault_recovery(
    *,
    key_adapter: KeyLifecycleAdapter | None = None,
    db_path: Path | None = None,
) -> VaultDiagnostics:
    """Verify key + decrypt self-test and durably mark operator confirmation in SQLite."""
    adapter = _resolve_adapter(key_adapter)
    resolved_db = _resolve_db_path(db_path)

    loaded = adapter.load_master_key()
    if loaded.status != "ok" or loaded.master_key is None:
        raise KeyLifecycleError(loaded.status)
    if not _verify_ephemeral_self_test(loaded.master_key):
        raise KeyLifecycleError("self_test_failed")

    db_state = inspect_db_state(resolved_db)
    if db_state.corrupted:
        raise KeyLifecycleError("vault_corrupted")

    store = DocumentStore(key_adapter=adapter, db_path=resolved_db)
    failure_code: str | None = None
    try:
        store.initialize()
        store.acknowledge_recovery()
        store.verify_self_test()
    except VaultCorruptionError:
        failure_code = "self_test_failed"
    except VaultNotReadyError:
        failure_code = "key_unavailable"
    except sqlite3.Error, OSError:
        failure_code = "vault_corrupted"
    if failure_code is not None:
        raise KeyLifecycleError(failure_code)

    diag = inspect_vault(key_adapter=adapter, db_path=resolved_db)
    if diag.state != "ready":
        raise KeyLifecycleError(
            "self_test_failed" if diag.self_test == "failed" else "key_unavailable"
        )
    _LOG.info("documents: recovery confirmation recorded; vault ready")
    return diag
