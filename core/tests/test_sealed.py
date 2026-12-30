import secrets
from dataclasses import replace

import pytest
from nm_core.keychain import KeyLoadResult
from nm_core.sealed import (
    KeyUnavailable,
    SealedOpenError,
    load_or_create_key,
    open_sealed,
    seal,
)

CONTEXT = "linear|conn-1|access|1"


def test_seal_round_trip_and_context_binding():
    key = secrets.token_bytes(32)
    sealed = seal(key, b"token-value", CONTEXT)
    assert open_sealed(key, sealed, CONTEXT) == b"token-value"
    assert b"token-value" not in sealed.ciphertext

    with pytest.raises(SealedOpenError):
        open_sealed(key, sealed, "linear|conn-1|refresh|1")
    tampered = replace(
        sealed, ciphertext=bytes([sealed.ciphertext[0] ^ 1]) + sealed.ciphertext[1:]
    )
    with pytest.raises(SealedOpenError):
        open_sealed(key, tampered, CONTEXT)
    with pytest.raises(SealedOpenError):
        open_sealed(secrets.token_bytes(32), sealed, CONTEXT)


class FakeKeychain:
    """One Keychain item; `rival` is a key another process stores first."""

    def __init__(self, *, status="key_missing", rival=None):
        self.status = status
        self.key = None
        self.rival = rival
        self.stores = 0

    def load_master_key(self):
        if self.key is not None:
            return KeyLoadResult("ok", self.key)
        return KeyLoadResult(self.status)

    def check_presence(self):
        return "present" if self.key is not None else "key_missing"

    def store_master_key(self, master_key):
        self.stores += 1
        if self.status != "key_missing":
            return self.status
        if self.rival is not None:
            self.key = self.rival
        if self.key is not None:
            return "already_exists"
        self.key = master_key
        return "ok"


def test_load_or_create_key_creates_once_and_reads_the_race_winner():
    fake = FakeKeychain()
    created = load_or_create_key("svc", "acct", adapter=fake)
    assert len(created) == 32
    assert load_or_create_key("svc", "acct", adapter=fake) == created
    assert fake.stores == 1

    rival = secrets.token_bytes(32)
    raced = FakeKeychain(rival=rival)
    assert load_or_create_key("svc", "acct", adapter=raced) == rival

    with pytest.raises(KeyUnavailable):
        load_or_create_key(
            "svc", "acct", adapter=FakeKeychain(status="keychain_locked")
        )
