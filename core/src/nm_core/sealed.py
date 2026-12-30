"""AES-256-GCM sealed secrets under a Keychain-held 256-bit key.

`seal` and `open_sealed` bind each ciphertext to a caller-given context (for example
a JSON array of provider, connection id, kind, and key version: an unambiguous
encoding) through the GCM additional data, so a sealed row cannot be moved into
another slot. `load_or_create_key` returns the key
from the login Keychain and creates a random one when the item is absent.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .errors import SafeError
from .keychain import (
    MASTER_KEY_BYTES,
    KeyLifecycleAdapter,
    keychain_adapter,
    validate_master_key,
)

NONCE_BYTES = 12


class KeyUnavailable(SafeError):
    """The sealing key cannot be read or created (for example a locked Keychain)."""

    def __init__(self) -> None:
        super().__init__("key_unavailable")


class SealedOpenError(SafeError):
    """The ciphertext, nonce, key, or context does not match."""

    def __init__(self) -> None:
        super().__init__("sealed_open_failed")


@dataclass(frozen=True, slots=True)
class Sealed:
    nonce: bytes
    ciphertext: bytes

    def __repr__(self) -> str:
        return f"Sealed(ciphertext_bytes={len(self.ciphertext)})"


def seal(key: bytes, plaintext: bytes, context: str) -> Sealed:
    """Encrypt `plaintext` with a fresh 96-bit random nonce, bound to `context`."""
    nonce = secrets.token_bytes(NONCE_BYTES)
    aead = AESGCM(validate_master_key(key))
    return Sealed(nonce, aead.encrypt(nonce, plaintext, context.encode()))


def open_sealed(key: bytes, sealed: Sealed, context: str) -> bytes:
    """Decrypt `sealed`; raise `SealedOpenError` on any mismatch or tampering."""
    aead = AESGCM(validate_master_key(key))
    try:
        return aead.decrypt(sealed.nonce, sealed.ciphertext, context.encode())
    except InvalidTag, ValueError:
        raise SealedOpenError() from None


def load_or_create_key(
    service: str, account: str, *, adapter: KeyLifecycleAdapter | None = None
) -> bytes:
    """Return the Keychain key for (service, account), creating it when absent.

    Two processes may both see the item missing; the Keychain refuses the second
    create as a duplicate, and that process reads the winner's key.
    """
    adapter = adapter if adapter is not None else keychain_adapter(service, account)
    loaded = adapter.load_master_key()
    if loaded.status == "ok" and loaded.master_key is not None:
        return loaded.master_key
    if loaded.status != "key_missing":
        raise KeyUnavailable()
    written = adapter.store_master_key(secrets.token_bytes(MASTER_KEY_BYTES))
    if written not in ("ok", "already_exists"):
        raise KeyUnavailable()
    loaded = adapter.load_master_key()
    if loaded.status != "ok" or loaded.master_key is None:
        raise KeyUnavailable()
    return loaded.master_key
