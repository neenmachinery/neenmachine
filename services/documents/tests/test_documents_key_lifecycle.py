"""Risky-path tests for NM-268 S1b key lifecycle, Keychain adapter, and seams.

SAFETY INVARIANTS:
- NEVER touches, queries, unlocks, locks, or writes macOS `login.keychain-db`.
- Deterministic Security.framework fake tests run on both macOS and Linux CI.
- macOS-only integration tests create a disposable isolated `.keychain-db` in a
  mode-0700 `tmp_path` directory (never added to the user search list), delete it
  with `SecKeychainDelete` in `finally:`, and assert the user keychain search
  list is identical before and after.
"""

from __future__ import annotations

import ctypes
import io
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest
from nm_core.errors import SafeError
from nm_core.keychain import (
    ERR_SEC_AUTH_FAILED,
    ERR_SEC_DUPLICATE_ITEM,
    ERR_SEC_INTERACTION_NOT_ALLOWED,
    ERR_SEC_ITEM_NOT_FOUND,
    ERR_SEC_NO_SUCH_KEYCHAIN,
    ERR_SEC_SUCCESS,
    K_SEC_UNLOCK_STATE_STATUS,
    MASTER_KEY_BYTES,
    DarwinKeychainAdapter,
    UnsupportedPlatformKeyAdapter,
)
from nm_svc_documents import (
    KEYCHAIN_ACCOUNT,
    KEYCHAIN_SERVICE,
    RECOVERY_KEY_LEN,
    RECOVERY_KEY_PREFIX,
    DocumentStore,
    InMemoryKeyAdapter,
    KeyLifecycleError,
    VaultCorruptionError,
    VaultNotReadyError,
    acknowledge_vault_recovery,
    default_key_adapter,
    encode_recovery_key,
    generate_master_key,
    init_vault_key,
    inspect_db_state,
    inspect_vault,
    parse_recovery_key,
    restore_vault_key,
)

WORKTREE_ROOT = Path(__file__).resolve().parents[3]


class UnreadSentinelStream:
    def __init__(self) -> None:
        self.read_calls = 0

    def read(self, size: int = -1) -> bytes:
        self.read_calls += 1
        raise AssertionError("body stream must not be read while vault is not ready")


def _assert_fixed_lifecycle_error(
    exc: BaseException, *, expected_code: str, canary: str | None = None
) -> None:
    assert isinstance(exc, KeyLifecycleError)
    assert isinstance(exc, SafeError)
    assert exc.code == expected_code
    assert str(exc) == expected_code
    assert exc.args == (expected_code,)
    assert exc.__cause__ is None
    assert exc.__context__ is None
    if canary is not None:
        assert canary not in str(exc)
        assert all(canary not in repr(arg) for arg in exc.args)


def _init_and_capture(adapter, db_path: Path) -> str:
    delivered: list[str] = []

    def _deliver(value: str) -> None:
        assert adapter.check_presence() == "key_missing"
        delivered.append(value)

    init_vault_key(_deliver, key_adapter=adapter, db_path=db_path)
    assert len(delivered) == 1
    return delivered[0]


def _forbid_delivery(_: str) -> None:
    raise AssertionError("deliver_recovery must not run when preconditions fail")


# ---------------------------------------------------------------------------
# Deterministic Security.framework fake (runs on both macOS and Linux CI)
# ---------------------------------------------------------------------------


class FakeSecurityBindings:
    """In-memory Security.framework fake enforcing handle and UI invariants."""

    def __init__(
        self,
        *,
        keychain_exists: bool = True,
        unlocked: bool = True,
        acl_allows_read: bool = True,
        set_ui_status: int = ERR_SEC_SUCCESS,
        get_ui_status: int = ERR_SEC_SUCCESS,
        ui_stays_allowed: bool = False,
        open_status: int = ERR_SEC_SUCCESS,
        locked_error_code: int = ERR_SEC_AUTH_FAILED,
        on_before_find: Callable[[FakeSecurityBindings], None] | None = None,
        fail_create_access: int = ERR_SEC_SUCCESS,
        empty_acl_list: bool = False,
        null_acl_list: bool = False,
        fail_acl_set: int = ERR_SEC_SUCCESS,
        override_create_status: int | None = None,
    ) -> None:
        self.keychain_exists = keychain_exists
        self.unlocked = unlocked
        self.acl_allows_read = acl_allows_read
        self.set_ui_status = set_ui_status
        self.get_ui_status = get_ui_status
        self.ui_stays_allowed = ui_stays_allowed
        self.open_status = open_status
        self.locked_error_code = locked_error_code
        self.on_before_find = on_before_find
        self.fail_create_access = fail_create_access
        self.empty_acl_list = empty_acl_list
        self.null_acl_list = null_acl_list
        self.fail_acl_set = fail_acl_set
        self.override_create_status = override_create_status

        self.ui_allowed: bool = True
        self.items: dict[tuple[bytes, bytes], dict[str, object]] = {}
        self.events: list[str] = []
        self.opened_paths: list[bytes] = []
        self.fetch_secret_flags: list[bool] = []
        self.acl_authorizations_queried: list[str] = []

        self._next_handle = 100
        self.live_handles: set[int] = set()
        self._access_state: dict[int, dict[str, object]] = {}
        self._acl_lists: dict[int, list[int]] = {}
        self._acl_to_access: dict[int, int] = {}

    def _alloc(self) -> int:
        handle = self._next_handle
        self._next_handle += 1
        self.live_handles.add(handle)
        return handle

    def set_user_interaction_allowed(self, allowed: bool) -> int:
        self.events.append(f"set_ui:{allowed}")
        if self.set_ui_status != ERR_SEC_SUCCESS:
            return self.set_ui_status
        if not self.ui_stays_allowed:
            self.ui_allowed = bool(allowed)
        return ERR_SEC_SUCCESS

    def get_user_interaction_allowed(self) -> tuple[int, bool]:
        self.events.append("get_ui")
        return self.get_ui_status, self.ui_allowed

    def open_keychain(self, path_utf8: bytes) -> tuple[int, int]:
        assert self.ui_allowed is False, (
            "UI interaction must be disabled before open_keychain"
        )
        self.events.append("open_keychain")
        self.opened_paths.append(path_utf8)
        if self.open_status != ERR_SEC_SUCCESS:
            return self.open_status, 0
        return ERR_SEC_SUCCESS, self._alloc()

    def get_status(self, kc_handle: int) -> tuple[int, int]:
        assert kc_handle in self.live_handles
        self.events.append("get_status")
        if not self.keychain_exists:
            return ERR_SEC_NO_SUCH_KEYCHAIN, 0
        return ERR_SEC_SUCCESS, (K_SEC_UNLOCK_STATE_STATUS if self.unlocked else 0)

    def find_generic_password(
        self,
        kc_handle: int,
        service: bytes,
        account: bytes,
        *,
        fetch_secret: bool,
    ) -> tuple[int, bytes | None]:
        assert kc_handle in self.live_handles
        assert self.ui_allowed is False, "UI interaction must stay disabled during find"
        self.events.append(f"find:secret={fetch_secret}")
        self.fetch_secret_flags.append(fetch_secret)
        if self.on_before_find is not None:
            self.on_before_find(self)
        if not self.keychain_exists:
            return ERR_SEC_ITEM_NOT_FOUND, None
        entry = self.items.get((service, account))
        if entry is None:
            return ERR_SEC_ITEM_NOT_FOUND, None
        if not fetch_secret:
            # Metadata-only check works identically while locked or unlocked.
            return ERR_SEC_SUCCESS, None
        if not self.unlocked:
            return self.locked_error_code, None
        if not self.acl_allows_read or not entry["decrypt_all_apps"]:
            return ERR_SEC_AUTH_FAILED, None
        return ERR_SEC_SUCCESS, entry["secret"]  # type: ignore[return-value]

    def create_access_with_empty_acl(self, description: bytes) -> tuple[int, int]:
        assert self.ui_allowed is False
        self.events.append("create_access")
        if self.fail_create_access != ERR_SEC_SUCCESS:
            return self.fail_create_access, 0
        handle = self._alloc()
        self._access_state[handle] = {
            "description": description,
            "decrypt_all_apps": False,
            "change_acl_trusted_apps": 0,
        }
        return ERR_SEC_SUCCESS, handle

    def copy_matching_acl_list(self, access_handle: int, authorization: str) -> int:
        assert access_handle in self._access_state
        self.events.append(f"copy_acl:{authorization}")
        self.acl_authorizations_queried.append(authorization)
        if self.null_acl_list:
            return 0
        list_handle = self._alloc()
        if self.empty_acl_list:
            self._acl_lists[list_handle] = []
        else:
            acl_id = 9000 + access_handle
            self._acl_lists[list_handle] = [acl_id]
            self._acl_to_access[acl_id] = access_handle
        return list_handle

    def acl_list_count(self, acls_handle: int) -> int:
        assert acls_handle in self._acl_lists
        return len(self._acl_lists[acls_handle])

    def acl_list_get(self, acls_handle: int, index: int) -> int:
        return self._acl_lists[acls_handle][index]

    def acl_set_all_applications(self, acl_handle: int, description: bytes) -> int:
        self.events.append("acl_set_all_apps")
        if self.fail_acl_set != ERR_SEC_SUCCESS:
            return self.fail_acl_set
        access_handle = self._acl_to_access[acl_handle]
        self._access_state[access_handle]["decrypt_all_apps"] = True
        return ERR_SEC_SUCCESS

    def create_generic_password(
        self,
        kc_handle: int,
        service: bytes,
        account: bytes,
        secret: bytes,
        access_handle: int,
    ) -> int:
        assert kc_handle in self.live_handles
        assert access_handle in self._access_state
        assert self.ui_allowed is False
        self.events.append("create_item")
        if self.override_create_status is not None:
            return self.override_create_status
        if not self.keychain_exists:
            return ERR_SEC_NO_SUCH_KEYCHAIN
        if not self.unlocked:
            return self.locked_error_code
        key = (service, account)
        if key in self.items:
            return ERR_SEC_DUPLICATE_ITEM
        state = self._access_state[access_handle]
        self.items[key] = {
            "secret": secret,
            "decrypt_all_apps": state["decrypt_all_apps"],
            "change_acl_trusted_apps": state["change_acl_trusted_apps"],
        }
        return ERR_SEC_SUCCESS

    def release(self, handle: int) -> None:
        assert handle in self.live_handles, f"double/invalid release of {handle}"
        self.live_handles.remove(handle)


# ---------------------------------------------------------------------------
# 1. Deterministic Security.framework adapter tests (macOS & Linux)
# ---------------------------------------------------------------------------


def test_darwin_adapter_disables_ui_before_open_and_sets_decrypt_acl_only(tmp_path):
    kc_path = tmp_path / "fake.keychain-db"
    fake = FakeSecurityBindings()
    adapter = DarwinKeychainAdapter(
        service=KEYCHAIN_SERVICE,
        account=KEYCHAIN_ACCOUNT,
        keychain_path=kc_path,
        bindings=fake,
    )
    key = generate_master_key()

    assert adapter.check_presence() == "key_missing"
    assert fake.fetch_secret_flags == [False]
    assert fake.events[:3] == ["set_ui:False", "get_ui", "open_keychain"]
    assert fake.opened_paths == [str(kc_path).encode("utf-8")]
    assert fake.live_handles == set()

    assert adapter.store_master_key(key) == "ok"
    assert fake.acl_authorizations_queried == ["decrypt"]
    stored = fake.items[(KEYCHAIN_SERVICE.encode(), KEYCHAIN_ACCOUNT.encode())]
    assert stored["secret"] == key
    assert stored["decrypt_all_apps"] is True
    assert stored["change_acl_trusted_apps"] == 0
    assert fake.live_handles == set()

    # Duplicate write refuses atomically and preserves original key.
    other = generate_master_key()
    assert adapter.store_master_key(other) == "already_exists"
    assert stored["secret"] == key
    assert fake.live_handles == set()

    # Metadata-only presence check does not request secret bytes.
    assert adapter.check_presence() == "present"
    assert fake.fetch_secret_flags[-1] is False

    # Read returns the exact 32-byte key and never exposes it in repr/str.
    loaded = adapter.load_master_key()
    assert loaded.status == "ok"
    assert loaded.master_key == key
    assert key.hex() not in f"{adapter!r} {adapter!s} {loaded!r} {loaded!s}"
    assert str(kc_path) not in f"{adapter!r} {adapter!s}"
    assert fake.live_handles == set()


def test_darwin_adapter_fails_closed_if_ui_cannot_be_disabled(tmp_path):
    kc_path = tmp_path / "fake.keychain-db"
    for kwargs in (
        {"set_ui_status": -50},
        {"get_ui_status": -50},
        {"ui_stays_allowed": True},
    ):
        fake = FakeSecurityBindings(**kwargs)
        adapter = DarwinKeychainAdapter(
            service=KEYCHAIN_SERVICE,
            account=KEYCHAIN_ACCOUNT,
            keychain_path=kc_path,
            bindings=fake,
        )
        assert adapter.load_master_key().status == "keychain_error"
        assert adapter.check_presence() == "keychain_error"
        assert adapter.store_master_key(generate_master_key()) == "keychain_error"
        assert fake.opened_paths == [], (
            "must never open keychain when UI disable is unverified"
        )
        assert fake.live_handles == set()


@pytest.mark.parametrize(
    "locked_code", [ERR_SEC_AUTH_FAILED, ERR_SEC_INTERACTION_NOT_ALLOWED]
)
def test_darwin_adapter_raced_lock_fails_closed_without_prompt(tmp_path, locked_code):
    kc_path = tmp_path / "raced.keychain-db"

    def lock_between_open_and_find(bindings: FakeSecurityBindings) -> None:
        bindings.unlocked = False

    fake = FakeSecurityBindings(
        unlocked=True,
        locked_error_code=locked_code,
    )
    adapter = DarwinKeychainAdapter(
        service=KEYCHAIN_SERVICE,
        account=KEYCHAIN_ACCOUNT,
        keychain_path=kc_path,
        bindings=fake,
    )
    key = generate_master_key()
    assert adapter.store_master_key(key) == "ok"

    # Simulate external process locking the keychain right after SecKeychainOpen.
    fake.on_before_find = lock_between_open_and_find
    loaded = adapter.load_master_key()
    assert loaded.status == "keychain_locked"
    assert loaded.master_key is None
    assert fake.ui_allowed is False
    assert fake.live_handles == set()

    # Metadata-only presence check STILL succeeds while locked without reading secret.
    fake.on_before_find = None
    assert adapter.check_presence() == "present"
    assert fake.fetch_secret_flags[-1] is False

    # Write while locked fails closed with keychain_locked.
    fake_empty = FakeSecurityBindings(unlocked=False, locked_error_code=locked_code)
    adapter_empty = DarwinKeychainAdapter(
        service=KEYCHAIN_SERVICE,
        account=KEYCHAIN_ACCOUNT,
        keychain_path=kc_path,
        bindings=fake_empty,
    )
    assert adapter_empty.store_master_key(generate_master_key()) == "keychain_locked"
    assert fake_empty.items == {}
    assert fake_empty.live_handles == set()


def test_darwin_adapter_error_classifications_and_partial_acl_cleanup(tmp_path):
    kc_path = tmp_path / "errors.keychain-db"

    # Missing keychain file -> keychain_missing everywhere.
    missing = FakeSecurityBindings(keychain_exists=False)
    adapter_missing = DarwinKeychainAdapter(
        service=KEYCHAIN_SERVICE,
        account=KEYCHAIN_ACCOUNT,
        keychain_path=kc_path,
        bindings=missing,
    )
    assert adapter_missing.check_presence() == "keychain_missing"
    assert adapter_missing.load_master_key().status == "keychain_missing"
    assert adapter_missing.store_master_key(generate_master_key()) == "keychain_missing"
    assert missing.live_handles == set()

    # Unlocked keychain with denied ACL -> keychain_auth_failed.
    denied = FakeSecurityBindings(unlocked=True, acl_allows_read=False)
    adapter_denied = DarwinKeychainAdapter(
        service=KEYCHAIN_SERVICE,
        account=KEYCHAIN_ACCOUNT,
        keychain_path=kc_path,
        bindings=denied,
    )
    assert adapter_denied.store_master_key(generate_master_key()) == "ok"
    assert adapter_denied.load_master_key().status == "keychain_auth_failed"
    assert denied.live_handles == set()

    # Partial ACL setup failures leave zero items and release every handle.
    for fail_kwargs in (
        {"fail_create_access": -50},
        {"null_acl_list": True},
        {"empty_acl_list": True},
        {"fail_acl_set": -50},
        {"override_create_status": -50},
    ):
        partial = FakeSecurityBindings(**fail_kwargs)
        adapter_partial = DarwinKeychainAdapter(
            service=KEYCHAIN_SERVICE,
            account=KEYCHAIN_ACCOUNT,
            keychain_path=kc_path,
            bindings=partial,
        )
        assert (
            adapter_partial.store_master_key(generate_master_key()) == "keychain_error"
        )
        assert partial.items == {}
        assert partial.live_handles == set()

    # Corrupt/wrong-length secret stored in Keychain -> fail closed keychain_error.
    for bad_secret in (b"", b"short", b"x" * 64):
        bad_len = FakeSecurityBindings()
        bad_len.items[(KEYCHAIN_SERVICE.encode(), KEYCHAIN_ACCOUNT.encode())] = {
            "secret": bad_secret,
            "decrypt_all_apps": True,
            "change_acl_trusted_apps": 0,
        }
        loaded = DarwinKeychainAdapter(
            service=KEYCHAIN_SERVICE,
            account=KEYCHAIN_ACCOUNT,
            keychain_path=kc_path,
            bindings=bad_len,
        ).load_master_key()
        assert loaded.status == "keychain_error"
        assert loaded.master_key is None
        assert bad_len.live_handles == set()

    # Invalid path/service containing NUL or surrogate fails closed cleanly.
    bad_path_adapter = DarwinKeychainAdapter(
        service=KEYCHAIN_SERVICE,
        account=KEYCHAIN_ACCOUNT,
        keychain_path=Path("bad\x00path"),
        bindings=FakeSecurityBindings(),
    )
    assert bad_path_adapter.load_master_key().status == "keychain_error"
    assert bad_path_adapter.check_presence() == "keychain_error"
    assert bad_path_adapter.store_master_key(generate_master_key()) == "keychain_error"


# ---------------------------------------------------------------------------
# 2. Recovery key codec & canary non-leakage
# ---------------------------------------------------------------------------


def test_recovery_key_roundtrip_and_csprng_uniqueness():
    k1 = generate_master_key()
    k2 = generate_master_key()
    assert len(k1) == MASTER_KEY_BYTES == 32
    assert len(k2) == MASTER_KEY_BYTES == 32
    assert k1 != k2

    encoded = encode_recovery_key(k1)
    assert len(encoded) == RECOVERY_KEY_LEN == 78
    assert encoded.startswith(RECOVERY_KEY_PREFIX)
    assert parse_recovery_key(encoded) == k1


@pytest.mark.parametrize(
    ("bad_value", "canary"),
    [
        ("", None),
        ("   ", None),
        ("CANARY-WRONG-PREFIX-" + "a" * 58, "CANARY-WRONG-PREFIX"),
        (RECOVERY_KEY_PREFIX + "A" * 64, "AAAA"),
        (RECOVERY_KEY_PREFIX + "a" * 63, "a" * 20),
        (RECOVERY_KEY_PREFIX + "a" * 65, "a" * 20),
        (f" {RECOVERY_KEY_PREFIX}{'a' * 64}", "a" * 20),
        (f"{RECOVERY_KEY_PREFIX}{'a' * 64}\n", "a" * 20),
        (f"{RECOVERY_KEY_PREFIX}CANARYNONHEX{'0' * 52}", "CANARYNONHEX"),
        (f"{RECOVERY_KEY_PREFIX}{'0' * 63}\x00", None),
        (f"{RECOVERY_KEY_PREFIX}CANARY\udc00{'0' * 57}", "CANARY"),
        (b"nm-doc-key-v1:" + b"0" * 64, "0" * 20),
        (None, None),
    ],
)
def test_parse_recovery_key_rejects_malformed_inputs_without_canary_leak(
    bad_value, canary, caplog
):
    caplog.set_level(logging.DEBUG)
    with pytest.raises(Exception) as exc_info:
        parse_recovery_key(bad_value)  # type: ignore[arg-type]
    _assert_fixed_lifecycle_error(
        exc_info.value, expected_code="invalid_recovery_key", canary=canary
    )
    if canary is not None:
        logs = "\n".join(r.getMessage() for r in caplog.records)
        assert canary not in logs


# ---------------------------------------------------------------------------
# 3. Full key lifecycle, readiness, wrong key, and atomic DB state
# ---------------------------------------------------------------------------


def test_lifecycle_init_before_ack_not_ready_and_ack_enables_intake(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    db_path = tmp_path / "documents" / "documents.db"
    adapter = InMemoryKeyAdapter()

    # Initial status is key_absent and does NOT create documents.db.
    initial = inspect_vault(key_adapter=adapter, db_path=db_path)
    assert initial.state == "key_absent"
    assert initial.readiness == "setup_required"
    assert not db_path.exists()

    # Ack before key fails closed without creating documents.db.
    with pytest.raises(KeyLifecycleError) as no_key_exc:
        acknowledge_vault_recovery(key_adapter=adapter, db_path=db_path)
    _assert_fixed_lifecycle_error(no_key_exc.value, expected_code="key_missing")
    assert not db_path.exists()

    # Init generates a CSPRNG key, delivers recovery before storing, and leaves intake disabled.
    recovery = _init_and_capture(adapter, db_path)
    raw_key = parse_recovery_key(recovery)
    assert adapter.load_master_key().master_key == raw_key
    assert not db_path.exists()

    pre_ack = inspect_vault(key_adapter=adapter, db_path=db_path)
    assert pre_ack.state == "recovery_not_acknowledged"
    assert pre_ack.readiness == "setup_required"
    assert pre_ack.recovery_acknowledged is False
    assert pre_ack.self_test == "pending"

    # Store refuses intake unread before ack.
    store = DocumentStore(key_adapter=adapter, db_path=db_path)
    store.initialize()
    assert store.health() == {"status": "ok", "readiness": "setup_required"}
    sentinel = UnreadSentinelStream()
    with pytest.raises(VaultNotReadyError) as pre_exc:
        store.ingest(sentinel, mime="application/pdf", source_kind="web")
    assert str(pre_exc.value) == "setup_required"
    assert sentinel.read_calls == 0

    # Duplicate init and duplicate restore refuse overwrite and preserve original key.
    with pytest.raises(KeyLifecycleError) as dup_init:
        init_vault_key(_forbid_delivery, key_adapter=adapter, db_path=db_path)
    _assert_fixed_lifecycle_error(dup_init.value, expected_code="key_already_exists")
    assert adapter.load_master_key().master_key == raw_key

    other_recovery = encode_recovery_key(generate_master_key())
    with pytest.raises(KeyLifecycleError) as dup_restore:
        restore_vault_key(other_recovery, key_adapter=adapter, db_path=db_path)
    _assert_fixed_lifecycle_error(dup_restore.value, expected_code="key_already_exists")
    assert adapter.load_master_key().master_key == raw_key

    # Acknowledge recovery enables readiness and persists self-test atomically.
    ready = acknowledge_vault_recovery(key_adapter=adapter, db_path=db_path)
    assert ready.state == "ready"
    assert ready.readiness == "ready"
    assert ready.recovery_acknowledged is True
    assert ready.self_test == "ok"
    assert (os.stat(db_path.parent).st_mode & 0o777) == 0o700
    assert (os.stat(db_path).st_mode & 0o777) == 0o600

    # Repeat acknowledge with the same key is idempotent and preserves timestamp.
    with closing(sqlite3.connect(db_path)) as conn:
        first_ack = conn.execute(
            "SELECT recovery_acknowledged_at FROM vault_state WHERE singleton = 1"
        ).fetchone()[0]
    acknowledge_vault_recovery(key_adapter=adapter, db_path=db_path)
    with closing(sqlite3.connect(db_path)) as conn:
        second_ack = conn.execute(
            "SELECT recovery_acknowledged_at FROM vault_state WHERE singleton = 1"
        ).fetchone()[0]
    assert second_ack == first_ack

    # Intake and decrypt now succeed.
    store.reload_key()
    assert store.health() == {"status": "ok", "readiness": "ready"}
    receipt = store.ingest(
        b"%PDF-1.4\n% synthetic-body\n%%EOF\n",
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "synthetic"},
    )
    assert store.open_original(receipt.id) == b"%PDF-1.4\n% synthetic-body\n%%EOF\n"

    # Logs must never contain the recovery value or raw hex key.
    logs = "\n".join(r.getMessage() for r in caplog.records)
    assert recovery not in logs
    assert raw_key.hex() not in logs


def test_wrong_key_and_restored_db_fail_closed_without_partial_state(tmp_path):
    db_path = tmp_path / "documents" / "documents.db"
    adapter_a = InMemoryKeyAdapter()
    recovery_a = _init_and_capture(adapter_a, db_path)
    acknowledge_vault_recovery(key_adapter=adapter_a, db_path=db_path)

    store_a = DocumentStore(key_adapter=adapter_a, db_path=db_path)
    store_a.initialize()
    receipt = store_a.ingest(
        b"%PDF-1.4\n% secret-fixture\n%%EOF\n",
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "fixture"},
    )

    # Fresh empty keychain + existing acknowledged DB:
    # 1) init must refuse (vault_already_initialized) without delivering or writing to Keychain.
    empty_adapter = InMemoryKeyAdapter()
    with pytest.raises(KeyLifecycleError) as init_exc:
        init_vault_key(_forbid_delivery, key_adapter=empty_adapter, db_path=db_path)
    _assert_fixed_lifecycle_error(
        init_exc.value, expected_code="vault_already_initialized"
    )
    assert empty_adapter.check_presence() == "key_missing"

    # 2) restore with WRONG recovery key fails closed (self_test_failed) WITHOUT writing to Keychain.
    wrong_recovery = encode_recovery_key(generate_master_key())
    with pytest.raises(KeyLifecycleError) as wrong_restore:
        restore_vault_key(wrong_recovery, key_adapter=empty_adapter, db_path=db_path)
    _assert_fixed_lifecycle_error(wrong_restore.value, expected_code="self_test_failed")
    assert empty_adapter.check_presence() == "key_missing"

    # 3) If wrong key is already loaded against acknowledged DB, status/ack/store all fail closed.
    wrong_adapter = InMemoryKeyAdapter.from_key(parse_recovery_key(wrong_recovery))
    diag_wrong = inspect_vault(key_adapter=wrong_adapter, db_path=db_path)
    assert diag_wrong.state == "self_test_failed"
    assert diag_wrong.readiness == "key_unavailable"
    assert diag_wrong.self_test == "failed"

    with pytest.raises(KeyLifecycleError) as wrong_ack:
        acknowledge_vault_recovery(key_adapter=wrong_adapter, db_path=db_path)
    _assert_fixed_lifecycle_error(wrong_ack.value, expected_code="self_test_failed")

    store_wrong = DocumentStore(key_adapter=wrong_adapter, db_path=db_path)
    store_wrong.initialize()
    assert store_wrong.health() == {"status": "ok", "readiness": "key_unavailable"}
    sentinel = UnreadSentinelStream()
    with pytest.raises(VaultNotReadyError) as ingest_exc:
        store_wrong.ingest(sentinel, mime="application/pdf", source_kind="web")
    assert str(ingest_exc.value) == "key_unavailable"
    assert sentinel.read_calls == 0
    with pytest.raises(VaultCorruptionError):
        store_wrong.open_document(receipt.id)

    # 4) Restoring the RIGHT recovery key succeeds and makes vault ready immediately.
    restored_diag = restore_vault_key(
        recovery_a, key_adapter=empty_adapter, db_path=db_path
    )
    assert restored_diag.state == "ready"
    assert restored_diag.readiness == "ready"
    store_ok = DocumentStore(key_adapter=empty_adapter, db_path=db_path)
    store_ok.initialize()
    assert store_ok.open_original(receipt.id) == b"%PDF-1.4\n% secret-fixture\n%%EOF\n"


def test_acknowledge_recovery_atomic_db_rollback_and_corruption_guard(tmp_path):
    db_path = tmp_path / "documents" / "documents.db"
    adapter = InMemoryKeyAdapter.from_seed(b"atomic-ack-seed")
    store = DocumentStore(key_adapter=adapter, db_path=db_path)
    store.initialize()

    # Inject a SQLite trigger that aborts UPDATE on vault_state; verify rollback leaves clean NULL state.
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            """
            CREATE TRIGGER abort_vault_state_update
            BEFORE UPDATE ON vault_state
            BEGIN
                SELECT RAISE(ABORT, 'injected_ack_failure');
            END
            """
        )
        conn.commit()

    with pytest.raises(KeyLifecycleError) as fail_exc:
        acknowledge_vault_recovery(key_adapter=adapter, db_path=db_path)
    _assert_fixed_lifecycle_error(fail_exc.value, expected_code="vault_corrupted")

    db_state = inspect_db_state(db_path)
    assert db_state.recovery_acknowledged is False
    assert db_state.self_test is None
    assert db_state.corrupted is False
    assert store.readiness() == "setup_required"

    # Remove trigger -> acknowledge succeeds cleanly.
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DROP TRIGGER abort_vault_state_update")
        conn.commit()

    ready = acknowledge_vault_recovery(key_adapter=adapter, db_path=db_path)
    assert ready.state == "ready"

    # Ingest a document, then simulate DB tampering clearing recovery_acknowledged_at.
    store.ingest(b"%PDF-1.4\n%%EOF\n", mime="application/pdf", source_kind="web")
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "UPDATE vault_state SET recovery_acknowledged_at = NULL, "
            "self_test_nonce = NULL, self_test_ciphertext = NULL WHERE singleton = 1"
        )
        conn.commit()

    assert inspect_db_state(db_path).corrupted is True
    with pytest.raises(KeyLifecycleError) as corrupt_ack:
        acknowledge_vault_recovery(key_adapter=adapter, db_path=db_path)
    _assert_fixed_lifecycle_error(corrupt_ack.value, expected_code="vault_corrupted")
    with pytest.raises(KeyLifecycleError) as corrupt_init:
        init_vault_key(
            _forbid_delivery, key_adapter=InMemoryKeyAdapter(), db_path=db_path
        )
    _assert_fixed_lifecycle_error(corrupt_init.value, expected_code="vault_corrupted")


def test_init_vault_key_delivers_before_store_handles_output_and_store_failures(
    tmp_path, caplog
):
    caplog.set_level(logging.DEBUG)
    db_path = tmp_path / "preexisting" / "documents.db"
    order: list[str] = []

    class _RecordingKeyAdapter(InMemoryKeyAdapter):
        def store_master_key(self, master_key: bytes):
            order.append("store")
            return super().store_master_key(master_key)

    adapter = _RecordingKeyAdapter()
    # Pre-existing unacknowledged DB (e.g. service started before init).
    DocumentStore(key_adapter=adapter, db_path=db_path).initialize()

    with pytest.raises(TypeError):
        init_vault_key(None, key_adapter=adapter, db_path=db_path)  # type: ignore[arg-type]

    # Delivery output errors map to fixed content-free recovery_output_failed,
    # retain no key, leave DB unacknowledged, and never leak recovery material.
    leaked_candidates: list[str] = []

    def _make_failing_deliver(kind: str):
        def _deliver(value: str) -> None:
            assert adapter.check_presence() == "key_missing"
            leaked_candidates.append(value)
            if kind == "broken_pipe":
                raise BrokenPipeError(f"broken pipe {value}")
            if kind == "unicode_encode":
                raise UnicodeEncodeError("ascii", value, 0, 1, "cannot encode")
            raise ValueError(f"I/O operation on closed file: {value}")

        return _deliver

    for kind in ("broken_pipe", "unicode_encode", "closed_stream"):
        with pytest.raises(KeyLifecycleError) as out_exc:
            init_vault_key(
                _make_failing_deliver(kind), key_adapter=adapter, db_path=db_path
            )
        candidate = leaked_candidates[-1]
        raw_hex = parse_recovery_key(candidate).hex()
        _assert_fixed_lifecycle_error(
            out_exc.value,
            expected_code="recovery_output_failed",
            canary=candidate,
        )
        _assert_fixed_lifecycle_error(
            out_exc.value,
            expected_code="recovery_output_failed",
            canary=raw_hex,
        )
        assert order == []
        assert adapter.check_presence() == "key_missing"
        db_state = inspect_db_state(db_path)
        assert db_state.exists is True
        assert db_state.recovery_acknowledged is False
        assert db_state.self_test is None
        assert db_state.corrupted is False

    # Retry on the same adapter succeeds with deliver-before-store ordering and leaves DB unacknowledged.
    delivered: list[str] = []

    def _deliver_ok(value: str) -> None:
        assert adapter.check_presence() == "key_missing"
        order.append("deliver")
        delivered.append(value)

    init_vault_key(_deliver_ok, key_adapter=adapter, db_path=db_path)
    assert order == ["deliver", "store"]
    assert len(delivered) == 1
    assert adapter.load_master_key().master_key == parse_recovery_key(delivered[0])
    assert inspect_db_state(db_path).recovery_acknowledged is False
    assert (
        acknowledge_vault_recovery(key_adapter=adapter, db_path=db_path).state
        == "ready"
    )

    # Final store failure on locked Keychain leaves only an inert delivered value and no DB.
    locked_db = tmp_path / "locked" / "documents.db"
    fake_locked = FakeSecurityBindings(unlocked=False)
    locked_adapter = DarwinKeychainAdapter(
        service=KEYCHAIN_SERVICE,
        account=KEYCHAIN_ACCOUNT,
        keychain_path=tmp_path / "locked.keychain-db",
        bindings=fake_locked,
    )
    inert_locked: list[str] = []
    with pytest.raises(KeyLifecycleError) as locked_exc:
        init_vault_key(
            inert_locked.append, key_adapter=locked_adapter, db_path=locked_db
        )
    _assert_fixed_lifecycle_error(locked_exc.value, expected_code="keychain_locked")
    assert len(inert_locked) == 1
    assert fake_locked.items == {}
    assert fake_locked.live_handles == set()
    assert not locked_db.exists()

    # Concurrent duplicate race during delivery fails atomically via Keychain duplicate refusal,
    # preserving the winning key untouched and leaving the delivered value inert.
    race_db = tmp_path / "race" / "documents.db"
    fake_race = FakeSecurityBindings(unlocked=True)
    race_adapter = DarwinKeychainAdapter(
        service=KEYCHAIN_SERVICE,
        account=KEYCHAIN_ACCOUNT,
        keychain_path=tmp_path / "race.keychain-db",
        bindings=fake_race,
    )
    competing_key = generate_master_key()
    inert_race: list[str] = []

    def _deliver_with_concurrent_writer(value: str) -> None:
        inert_race.append(value)
        assert race_adapter.store_master_key(competing_key) == "ok"

    with pytest.raises(KeyLifecycleError) as race_exc:
        init_vault_key(
            _deliver_with_concurrent_writer,
            key_adapter=race_adapter,
            db_path=race_db,
        )
    _assert_fixed_lifecycle_error(race_exc.value, expected_code="key_already_exists")
    assert len(inert_race) == 1
    assert parse_recovery_key(inert_race[0]) != competing_key
    assert race_adapter.load_master_key().master_key == competing_key
    assert fake_race.live_handles == set()
    assert not race_db.exists()

    logs = "\n".join(r.getMessage() for r in caplog.records)
    for token in (*leaked_candidates, *delivered, *inert_locked, *inert_race):
        assert token not in logs
        assert parse_recovery_key(token).hex() not in logs
    assert competing_key.hex() not in logs


def test_key_cli_protocol_handshake_abort_and_argv_hygiene(tmp_path):
    from nm_svc_documents.key_cli import run_cli

    data_root = tmp_path / "data"
    adapter = InMemoryKeyAdapter()

    # Extra args / unknown action / NUL path refuse with exit 1 and echo nothing.
    for bad_argv in (
        ["restore", str(data_root), "SECRET_ARGV_CANARY_8822"],
        ["unknown", str(data_root)],
        ["status", f"{data_root}\x00bad"],
        ["status"],
    ):
        buf = io.StringIO()
        rc = run_cli(bad_argv, key_adapter=adapter, stdin=io.StringIO(""), stdout=buf)
        assert rc == 1
        assert buf.getvalue() == ""
        assert adapter.check_presence() == "key_missing"

    # init handshake abort (EOF, delivered=false, malformed JSON) retains no key.
    for bad_ack in (
        "",
        '{"schema_version":1,"delivered":false}\n',
        '{"schema_version":1,"delivered":"yes"}\n',
        "not-json\n",
    ):
        out = io.StringIO()
        rc = run_cli(
            ["init", str(data_root)],
            key_adapter=adapter,
            stdin=io.StringIO(bad_ack),
            stdout=out,
        )
        assert rc == 2
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        assert len(lines) == 2
        assert lines[0]["stage"] == "deliver_recovery"
        assert lines[1] == {
            "schema_version": 1,
            "ok": False,
            "error_code": "recovery_output_failed",
        }
        assert adapter.check_presence() == "key_missing"

    # init handshake with delivered=true stores exact delivered key.
    ok_out = io.StringIO()
    assert (
        run_cli(
            ["init", str(data_root)],
            key_adapter=adapter,
            stdin=io.StringIO('{"schema_version":1,"delivered":true}\n'),
            stdout=ok_out,
        )
        == 0
    )
    ok_lines = [json.loads(line) for line in ok_out.getvalue().splitlines()]
    assert len(ok_lines) == 2
    assert ok_lines[0]["stage"] == "deliver_recovery"
    assert ok_lines[1] == {"schema_version": 1, "ok": True, "action": "init"}
    recovery = ok_lines[0]["recovery_key"]
    assert adapter.load_master_key().master_key == parse_recovery_key(recovery)

    # status / doctor / acknowledge-recovery / restore emit strict schema v1 JSON.
    ack_out = io.StringIO()
    assert (
        run_cli(
            ["acknowledge-recovery", str(data_root)],
            key_adapter=adapter,
            stdin=io.StringIO(""),
            stdout=ack_out,
        )
        == 0
    )
    assert json.loads(ack_out.getvalue()) == {
        "schema_version": 1,
        "ok": True,
        "action": "acknowledge-recovery",
        "state": "ready",
    }

    doc_out = io.StringIO()
    assert (
        run_cli(
            ["doctor", str(data_root)],
            key_adapter=adapter,
            stdin=io.StringIO(""),
            stdout=doc_out,
        )
        == 0
    )
    doc_payload = json.loads(doc_out.getvalue())
    assert doc_payload["ok"] is True
    assert doc_payload["action"] == "doctor"
    assert [c["subject"] for c in doc_payload["checks"]] == [
        "documents key",
        "documents recovery",
        "documents self-test",
        "documents vault",
    ]
    assert all(c["good"] is True for c in doc_payload["checks"])

    fresh_adapter = InMemoryKeyAdapter()
    restore_out = io.StringIO()
    assert (
        run_cli(
            ["restore", str(data_root)],
            key_adapter=fresh_adapter,
            stdin=io.StringIO(recovery + "\n"),
            stdout=restore_out,
        )
        == 0
    )
    assert json.loads(restore_out.getvalue()) == {
        "schema_version": 1,
        "ok": True,
        "action": "restore",
        "state": "ready",
    }
    assert fresh_adapter.load_master_key().master_key == parse_recovery_key(recovery)


# ---------------------------------------------------------------------------
# 4. Linux / non-Darwin import & fail-closed adapter seam
# ---------------------------------------------------------------------------


def test_default_key_adapter_platform_selection_and_unsupported_fail_closed(
    monkeypatch, tmp_path
):
    from fastapi.testclient import TestClient
    from nm_svc_documents import app as docs_app

    darwin_adapter = default_key_adapter(platform="darwin")
    assert isinstance(darwin_adapter, DarwinKeychainAdapter)
    assert KEYCHAIN_SERVICE in repr(darwin_adapter)

    linux_adapter = default_key_adapter(platform="linux")
    assert isinstance(linux_adapter, UnsupportedPlatformKeyAdapter)
    assert linux_adapter.load_master_key().status == "key_unavailable"
    assert linux_adapter.check_presence() == "key_unavailable"
    assert linux_adapter.store_master_key(generate_master_key()) == "key_unavailable"

    # Production create_app() composes DarwinKeychainAdapter on darwin (pointing at a
    # monkeypatched disposable path here so login.keychain-db is never touched).
    fake = FakeSecurityBindings()
    monkeypatch.setattr(
        docs_app,
        "default_key_adapter",
        lambda: DarwinKeychainAdapter(
            service=KEYCHAIN_SERVICE,
            account=KEYCHAIN_ACCOUNT,
            keychain_path=tmp_path / "app-disposable.keychain-db",
            bindings=fake,
        ),
    )
    app = docs_app.create_app(db_path=tmp_path / "app-vault.db")
    with TestClient(app) as client:
        assert isinstance(app.state.store._key_adapter, DarwinKeychainAdapter)
        assert client.get("/documents/healthz").json() == {
            "status": "ok",
            "readiness": "setup_required",
        }


def test_linux_import_and_fake_seam_never_loads_macos_frameworks(tmp_path):
    script = """
import ctypes, sys, sysconfig
from pathlib import Path

# Prime stdlib sysconfig before overriding sys.platform so zoneinfo/pydantic
# does not look up a nonexistent host-crossed _sysconfigdata module.
sysconfig.get_config_vars()
sys.platform = "linux"

def _forbid_cdll(*args, **kwargs):
    raise AssertionError(f"CDLL must never be called on Linux: {args!r}")

ctypes.CDLL = _forbid_cdll

import nm_svc_documents
import nm_svc_documents.app as docs_app
import nm_svc_documents.key_cli as docs_key_cli
import nm_core.keychain as core_keychain
import nm_svc_documents.keychain as docs_keychain
import nm_svc_documents.lifecycle as docs_lifecycle
import nm_platform.cli as nm_cli
import nm_platform.doctor as nm_doctor
from fastapi.testclient import TestClient

adapter = docs_keychain.default_key_adapter()
assert isinstance(adapter, core_keychain.UnsupportedPlatformKeyAdapter)
assert adapter.load_master_key().status == "key_unavailable"
assert adapter.check_presence() == "key_unavailable"

# Even explicit DarwinKeychainAdapter fails closed cleanly without calling CDLL.
darwin_explicit = core_keychain.DarwinKeychainAdapter(
    service=docs_keychain.KEYCHAIN_SERVICE, account=docs_keychain.KEYCHAIN_ACCOUNT
)
assert darwin_explicit.load_master_key().status == "key_unavailable"
assert darwin_explicit.check_presence() == "key_unavailable"

# Production create_app() on Linux fails closed with key_unavailable.
app = docs_app.create_app(db_path=Path(sys.argv[1]))
with TestClient(app) as client:
    resp = client.get("/documents/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "readiness": "key_unavailable"}

# Fake in-memory seam works end-to-end on Linux.
fake = nm_svc_documents.InMemoryKeyAdapter()
delivered = []
docs_lifecycle.init_vault_key(delivered.append, key_adapter=fake, db_path=Path(sys.argv[2]))
assert len(delivered) == 1
rec = delivered[0]
diag = docs_lifecycle.acknowledge_vault_recovery(key_adapter=fake, db_path=Path(sys.argv[2]))
assert diag.state == "ready"
assert len(docs_keychain.parse_recovery_key(rec)) == 32
print("LINUX_SEAM_OK")
"""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(tmp_path / "linux-default.db"),
            str(tmp_path / "linux-fake.db"),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "LINUX_SEAM_OK" in proc.stdout


# ---------------------------------------------------------------------------
# 5. Real macOS Security.framework test on an isolated disposable .keychain-db
# ---------------------------------------------------------------------------


def _user_keychain_search_list() -> str:
    return subprocess.check_output(
        ["/usr/bin/security", "list-keychains", "-d", "user"],
        text=True,
        timeout=10,
    )


def _inspect_real_item_acl(
    kc_path: Path, service: str, account: str
) -> tuple[bool, bool, int]:
    """Read real item ACL metadata in-process (zero secret bytes accessed)."""
    sec = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
    cf = ctypes.CDLL(
        "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
    )
    sec.SecKeychainSetUserInteractionAllowed.argtypes = [ctypes.c_bool]
    sec.SecKeychainSetUserInteractionAllowed.restype = ctypes.c_int32
    sec.SecKeychainOpen.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
    sec.SecKeychainOpen.restype = ctypes.c_int32
    sec.SecKeychainFindGenericPassword.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_char_p,
        ctypes.c_uint32,
        ctypes.c_char_p,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    sec.SecKeychainFindGenericPassword.restype = ctypes.c_int32
    sec.SecKeychainItemCopyAccess.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    sec.SecKeychainItemCopyAccess.restype = ctypes.c_int32
    sec.SecAccessCopyMatchingACLList.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    sec.SecAccessCopyMatchingACLList.restype = ctypes.c_void_p
    sec.SecACLCopyContents.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_uint32),
    ]
    sec.SecACLCopyContents.restype = ctypes.c_int32
    cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
    cf.CFArrayGetCount.restype = ctypes.c_long
    cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
    cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFRelease.restype = None

    assert sec.SecKeychainSetUserInteractionAllowed(False) == 0
    kc = ctypes.c_void_p()
    assert sec.SecKeychainOpen(str(kc_path).encode("utf-8"), ctypes.byref(kc)) == 0
    try:
        svc_b = service.encode("utf-8")
        acct_b = account.encode("utf-8")
        item = ctypes.c_void_p()
        assert (
            sec.SecKeychainFindGenericPassword(
                kc,
                len(svc_b),
                svc_b,
                len(acct_b),
                acct_b,
                None,
                None,
                ctypes.byref(item),
            )
            == 0
        )
        try:
            access = ctypes.c_void_p()
            assert sec.SecKeychainItemCopyAccess(item, ctypes.byref(access)) == 0
            try:

                def _check(sym_name: str) -> tuple[bool, int]:
                    sym = ctypes.c_void_p.in_dll(sec, sym_name)
                    acls = sec.SecAccessCopyMatchingACLList(access, sym)
                    assert acls
                    try:
                        assert cf.CFArrayGetCount(acls) >= 1
                        acl = cf.CFArrayGetValueAtIndex(acls, 0)
                        apps = ctypes.c_void_p()
                        desc = ctypes.c_void_p()
                        prompt = ctypes.c_uint32(0)
                        assert (
                            sec.SecACLCopyContents(
                                acl,
                                ctypes.byref(apps),
                                ctypes.byref(desc),
                                ctypes.byref(prompt),
                            )
                            == 0
                        )
                        if desc.value:
                            cf.CFRelease(desc)
                        if not apps.value:
                            return True, -1
                        try:
                            return False, int(cf.CFArrayGetCount(apps))
                        finally:
                            cf.CFRelease(apps)
                    finally:
                        cf.CFRelease(acls)

                dec_all, _ = _check("kSecACLAuthorizationDecrypt")
                chg_all, chg_count = _check("kSecACLAuthorizationChangeACL")
                return dec_all, chg_all, chg_count
            finally:
                cf.CFRelease(access)
        finally:
            cf.CFRelease(item)
    finally:
        cf.CFRelease(kc)


def _create_disposable_keychain(path: Path) -> ctypes.c_void_p:
    sec = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
    sec.SecKeychainSetUserInteractionAllowed.argtypes = [ctypes.c_bool]
    sec.SecKeychainSetUserInteractionAllowed.restype = ctypes.c_int32
    sec.SecKeychainCreate.argtypes = [
        ctypes.c_char_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_bool,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    sec.SecKeychainCreate.restype = ctypes.c_int32
    assert sec.SecKeychainSetUserInteractionAllowed(False) == 0
    pw = os.urandom(16).hex().encode("ascii")
    kc = ctypes.c_void_p()
    st = int(
        sec.SecKeychainCreate(
            str(path).encode("utf-8"), len(pw), pw, False, None, ctypes.byref(kc)
        )
    )
    assert st == ERR_SEC_SUCCESS, f"SecKeychainCreate failed with {st}"
    return kc


def _lock_and_delete_helpers():
    sec = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
    cf = ctypes.CDLL(
        "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
    )
    sec.SecKeychainLock.argtypes = [ctypes.c_void_p]
    sec.SecKeychainLock.restype = ctypes.c_int32
    sec.SecKeychainDelete.argtypes = [ctypes.c_void_p]
    sec.SecKeychainDelete.restype = ctypes.c_int32
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFRelease.restype = None
    return sec, cf


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Security.framework test")
def test_real_disposable_keychain_lifecycle_lock_acl_restore_and_cleanup(tmp_path):
    search_before = _user_keychain_search_list()
    kc_dir = tmp_path / "isolated-kc"
    kc_dir.mkdir(mode=0o700)
    os.chmod(kc_dir, 0o700)
    kc1_path = kc_dir / "disposable-1.keychain-db"
    kc2_path = kc_dir / "disposable-2.keychain-db"
    missing_kc_path = kc_dir / "nonexistent.keychain-db"
    db1_path = tmp_path / "vault-1" / "documents.db"
    db2_path = tmp_path / "vault-2" / "documents.db"
    svc = "dev.neenmachine.documents.test.disposable"
    acct = "vault-master-key-test"

    sec, cf = _lock_and_delete_helpers()
    kc1_ref = _create_disposable_keychain(kc1_path)
    kc2_ref = _create_disposable_keychain(kc2_path)
    try:
        # Nonexistent disposable keychain reports keychain_missing.
        missing_adapter = DarwinKeychainAdapter(
            keychain_path=missing_kc_path, service=svc, account=acct
        )
        assert missing_adapter.check_presence() == "keychain_missing"
        assert missing_adapter.load_master_key().status == "keychain_missing"

        adapter1 = DarwinKeychainAdapter(
            keychain_path=kc1_path, service=svc, account=acct
        )
        assert adapter1.check_presence() == "key_missing"

        # 1. Init writes real 32-byte item with all-apps decrypt ACL and empty change ACL.
        recovery = _init_and_capture(adapter1, db1_path)
        raw_key = parse_recovery_key(recovery)
        dec_all, chg_all, chg_count = _inspect_real_item_acl(kc1_path, svc, acct)
        assert dec_all is True
        assert chg_all is False
        assert chg_count == 0

        # 2. Atomic duplicate refusal preserves original key.
        assert adapter1.store_master_key(generate_master_key()) == "already_exists"
        loaded = adapter1.load_master_key()
        assert loaded.status == "ok"
        assert loaded.master_key == raw_key

        # 3. Init before ack leaves intake disabled; ack enables readiness & round-trip.
        store1 = DocumentStore(key_adapter=adapter1, db_path=db1_path)
        store1.initialize()
        assert store1.readiness() == "setup_required"
        assert (
            acknowledge_vault_recovery(key_adapter=adapter1, db_path=db1_path).state
            == "ready"
        )
        store1.reload_key()
        assert store1.readiness() == "ready"
        payload = b"%PDF-1.4\n% disposable-keychain-fixture\n%%EOF\n"
        receipt = store1.ingest(
            payload,
            mime="application/pdf",
            source_kind="web",
            metadata={"display_name": "disposable"},
        )

        # 4. Lock disposable keychain -> immediate fail-closed without prompt, presence stays metadata-only.
        assert int(sec.SecKeychainLock(kc1_ref)) == ERR_SEC_SUCCESS
        t0 = time.monotonic()
        locked_load = adapter1.load_master_key()
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert locked_load.status == "keychain_locked"
        assert locked_load.master_key is None
        assert elapsed_ms < 1000.0
        assert adapter1.check_presence() == "present"
        assert (
            inspect_vault(key_adapter=adapter1, db_path=db1_path).state
            == "keychain_locked"
        )
        assert store1.reload_key() == "keychain_locked"
        assert store1.readiness() == "key_unavailable"
        sentinel = UnreadSentinelStream()
        with pytest.raises(VaultNotReadyError) as locked_ingest:
            store1.ingest(sentinel, mime="application/pdf", source_kind="web")
        assert str(locked_ingest.value) == "key_unavailable"
        assert sentinel.read_calls == 0

        # Write to locked keychain on a fresh account fails closed without prompt.
        adapter1_other = DarwinKeychainAdapter(
            keychain_path=kc1_path, service=svc, account="locked-write-test"
        )
        assert (
            adapter1_other.store_master_key(generate_master_key()) == "keychain_locked"
        )

        # 5. Copy DB snapshot and restore into second disposable keychain.
        db2_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(db1_path)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        shutil.copy2(db1_path, db2_path)
        adapter2 = DarwinKeychainAdapter(
            keychain_path=kc2_path, service=svc, account=acct
        )

        # Wrong recovery key fails closed without writing to kc2.
        with pytest.raises(KeyLifecycleError) as wrong_exc:
            restore_vault_key(
                encode_recovery_key(generate_master_key()),
                key_adapter=adapter2,
                db_path=db2_path,
            )
        _assert_fixed_lifecycle_error(wrong_exc.value, expected_code="self_test_failed")
        assert adapter2.check_presence() == "key_missing"

        # Correct recovery key restores into kc2 and decrypts original payload.
        assert (
            restore_vault_key(recovery, key_adapter=adapter2, db_path=db2_path).state
            == "ready"
        )
        store2 = DocumentStore(key_adapter=adapter2, db_path=db2_path)
        store2.initialize()
        assert store2.readiness() == "ready"
        assert store2.open_original(receipt.id) == payload
    finally:
        for ref in (kc1_ref, kc2_ref):
            try:
                assert int(sec.SecKeychainDelete(ref)) == ERR_SEC_SUCCESS
            finally:
                cf.CFRelease(ref)

    assert not kc1_path.exists()
    assert not kc2_path.exists()
    assert _user_keychain_search_list() == search_before
