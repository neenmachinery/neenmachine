"""Key-adapter seam for the documents vault.

Defines vault readiness and the deterministic/in-memory fake key adapter used by
tests. Key statuses, adapter protocols, and macOS Keychain access live in
`nm_core.keychain`.
"""

from __future__ import annotations

from typing import Literal

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from nm_core.keychain import (
    MASTER_KEY_BYTES,
    UNAVAILABLE_KEY_STATUSES,
    KeyLoadResult,
    KeyPresenceStatus,
    KeyStatus,
    KeyWriteStatus,
    validate_master_key,
)

_TEST_SEED_CONTEXT = b"nm-documents:test-seed:v1"

Readiness = Literal["ready", "setup_required", "key_unavailable"]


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
        return cls(status="ok", master_key=validate_master_key(master_key))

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
        checked = KeyLoadResult("ok", validate_master_key(master_key))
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
        validated = validate_master_key(master_key)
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
