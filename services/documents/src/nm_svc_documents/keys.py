"""Key-adapter seam for the documents vault.

Defines the read-only and lifecycle key adapter protocols, fixed status enums,
the fail-closed non-Darwin adapter, and the deterministic/in-memory fake seam
used by tests. Production macOS Keychain access lives in `keychain.py`.
"""

from __future__ import annotations

from typing import Literal, Protocol

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MASTER_KEY_BYTES = 32
_TEST_SEED_CONTEXT = b"nm-documents:test-seed:v1"

KeyStatus = Literal[
    "ok",
    "key_missing",
    "keychain_locked",
    "keychain_auth_failed",
    "keychain_missing",
    "keychain_error",
    "key_unavailable",
]
KeyPresenceStatus = Literal[
    "present",
    "key_missing",
    "keychain_missing",
    "keychain_error",
    "key_unavailable",
]
KeyWriteStatus = Literal[
    "ok",
    "already_exists",
    "keychain_locked",
    "keychain_auth_failed",
    "keychain_missing",
    "keychain_error",
    "key_unavailable",
]
Readiness = Literal["ready", "setup_required", "key_unavailable"]

KEY_STATUSES: frozenset[str] = frozenset(
    {
        "ok",
        "key_missing",
        "keychain_locked",
        "keychain_auth_failed",
        "keychain_missing",
        "keychain_error",
        "key_unavailable",
    }
)
KEY_PRESENCE_STATUSES: frozenset[str] = frozenset(
    {
        "present",
        "key_missing",
        "keychain_missing",
        "keychain_error",
        "key_unavailable",
    }
)
KEY_WRITE_STATUSES: frozenset[str] = frozenset(
    {
        "ok",
        "already_exists",
        "keychain_locked",
        "keychain_auth_failed",
        "keychain_missing",
        "keychain_error",
        "key_unavailable",
    }
)
UNAVAILABLE_KEY_STATUSES: frozenset[str] = frozenset(
    {
        "keychain_locked",
        "keychain_auth_failed",
        "keychain_missing",
        "keychain_error",
        "key_unavailable",
    }
)


def _validate_master_key(master_key: bytes) -> bytes:
    if type(master_key) is not bytes or len(master_key) != MASTER_KEY_BYTES:
        raise ValueError(f"master key must be exactly {MASTER_KEY_BYTES} raw bytes")
    return master_key


class KeyLoadResult:
    """Result of loading the vault master key; never exposes key bytes in repr/str."""

    __slots__ = ("_master_key", "status")

    def __init__(self, status: KeyStatus, master_key: bytes | None = None) -> None:
        if status not in KEY_STATUSES:
            raise ValueError(f"unknown key status: {status!r}")
        if status == "ok":
            if master_key is None:
                raise ValueError("status 'ok' requires a 32-byte master key")
            _validate_master_key(master_key)
        elif master_key is not None:
            raise ValueError("non-'ok' key status must not carry key material")
        self.status: KeyStatus = status
        self._master_key: bytes | None = master_key

    @property
    def master_key(self) -> bytes | None:
        return self._master_key

    def __repr__(self) -> str:
        return f"KeyLoadResult(status={self.status!r})"

    __str__ = __repr__


class KeyAdapter(Protocol):
    """Read-only master-key source used by the documents store at startup."""

    def load_master_key(self) -> KeyLoadResult: ...


class KeyLifecycleAdapter(KeyAdapter, Protocol):
    """Master-key adapter supporting presence checks and non-overwriting writes."""

    def check_presence(self) -> KeyPresenceStatus: ...

    def store_master_key(self, master_key: bytes) -> KeyWriteStatus: ...


class UnsupportedPlatformKeyAdapter:
    """Fail-closed production adapter on non-Darwin platforms (never exposes keys)."""

    def load_master_key(self) -> KeyLoadResult:
        return KeyLoadResult("key_unavailable")

    def check_presence(self) -> KeyPresenceStatus:
        return "key_unavailable"

    def store_master_key(self, master_key: bytes) -> KeyWriteStatus:
        _validate_master_key(master_key)
        return "key_unavailable"

    def __repr__(self) -> str:
        return "UnsupportedPlatformKeyAdapter()"

    __str__ = __repr__


class InMemoryKeyAdapter:
    """Deterministic or explicit in-memory master-key adapter for tests."""

    __slots__ = ("_master_key", "_present_override", "_status")

    def __init__(
        self,
        *,
        status: KeyStatus = "key_missing",
        master_key: bytes | None = None,
        present: bool | None = None,
    ) -> None:
        checked = KeyLoadResult(status, master_key)
        self._status: KeyStatus = checked.status
        self._master_key: bytes | None = checked.master_key
        self._present_override: bool | None = present

    @classmethod
    def from_key(cls, master_key: bytes) -> InMemoryKeyAdapter:
        return cls(status="ok", master_key=_validate_master_key(master_key))

    @classmethod
    def from_seed(cls, seed: bytes) -> InMemoryKeyAdapter:
        if type(seed) is not bytes or not seed:
            raise ValueError("seed must be non-empty bytes")
        derived = HKDF(
            algorithm=hashes.SHA256(),
            length=MASTER_KEY_BYTES,
            salt=None,
            info=_TEST_SEED_CONTEXT,
        ).derive(seed)
        return cls(status="ok", master_key=derived)

    @classmethod
    def unavailable(
        cls,
        status: KeyStatus = "key_unavailable",
        *,
        present: bool | None = None,
    ) -> InMemoryKeyAdapter:
        if status == "ok":
            raise ValueError("unavailable adapter cannot use status 'ok'")
        return cls(status=status, present=present)

    def set_key(self, master_key: bytes) -> None:
        checked = KeyLoadResult("ok", _validate_master_key(master_key))
        self._status = checked.status
        self._master_key = checked.master_key
        self._present_override = None

    def set_unavailable(
        self,
        status: KeyStatus = "key_unavailable",
        *,
        present: bool | None = None,
    ) -> None:
        if status == "ok":
            raise ValueError("unavailable status cannot be 'ok'")
        checked = KeyLoadResult(status)
        self._status = checked.status
        self._master_key = None
        self._present_override = present

    def load_master_key(self) -> KeyLoadResult:
        return KeyLoadResult(self._status, self._master_key)

    def check_presence(self) -> KeyPresenceStatus:
        if self._status == "ok":
            return "present"
        if self._status == "key_missing":
            return "key_missing"
        if self._status in {"keychain_missing", "keychain_error", "key_unavailable"}:
            return self._status  # type: ignore[return-value]
        if self._present_override is False:
            return "key_missing"
        return "present"

    def store_master_key(self, master_key: bytes) -> KeyWriteStatus:
        validated = _validate_master_key(master_key)
        if self._status == "ok":
            return "already_exists"
        if self._status in UNAVAILABLE_KEY_STATUSES:
            return self._status  # type: ignore[return-value]
        self._status = "ok"
        self._master_key = validated
        self._present_override = None
        return "ok"

    def __repr__(self) -> str:
        return f"InMemoryKeyAdapter(status={self._status!r})"

    __str__ = __repr__
