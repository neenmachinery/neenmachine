"""Documents vault Keychain item and recovery key codec.

The vault master key lives in the login Keychain item below, through the generic
`nm_core.keychain` adapter.
"""

from __future__ import annotations

import secrets

from nm_core.keychain import (
    MASTER_KEY_BYTES,
    KeyLifecycleAdapter,
    keychain_adapter,
    validate_master_key,
)

from .errors import KeyLifecycleError

KEYCHAIN_SERVICE = "dev.neenmachine.documents"
KEYCHAIN_ACCOUNT = "vault-master-key"

RECOVERY_KEY_PREFIX = "nm-doc-key-v1:"
RECOVERY_KEY_HEX_LEN = MASTER_KEY_BYTES * 2
RECOVERY_KEY_LEN = len(RECOVERY_KEY_PREFIX) + RECOVERY_KEY_HEX_LEN
_LOWER_HEX = frozenset("0123456789abcdef")


def generate_master_key() -> bytes:
    """Generate one 256-bit vault master key from the OS CSPRNG."""
    return secrets.token_bytes(MASTER_KEY_BYTES)


def encode_recovery_key(master_key: bytes) -> str:
    """Encode a 32-byte master key as its canonical single-line recovery value."""
    validated = validate_master_key(master_key)
    return f"{RECOVERY_KEY_PREFIX}{validated.hex()}"


def parse_recovery_key(value: str) -> bytes:
    """Validate and decode an exact canonical recovery value; never leaks input."""
    if (
        type(value) is not str
        or len(value) != RECOVERY_KEY_LEN
        or not value.startswith(RECOVERY_KEY_PREFIX)
    ):
        raise KeyLifecycleError("invalid_recovery_key")
    suffix = value[len(RECOVERY_KEY_PREFIX) :]
    if len(suffix) != RECOVERY_KEY_HEX_LEN or not all(
        ch in _LOWER_HEX for ch in suffix
    ):
        raise KeyLifecycleError("invalid_recovery_key")
    decoded: bytes | None = None
    try:
        decoded = bytes.fromhex(suffix)
    except ValueError:
        decoded = None
    if decoded is None or len(decoded) != MASTER_KEY_BYTES:
        raise KeyLifecycleError("invalid_recovery_key")
    return decoded


def default_key_adapter(*, platform: str | None = None) -> KeyLifecycleAdapter:
    """Compose the vault's Keychain adapter on Darwin and fail closed elsewhere."""
    return keychain_adapter(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, platform=platform)
