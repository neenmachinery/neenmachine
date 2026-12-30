"""Envelope encryption and keyed-digest primitives for the documents vault.

Design contract:
- HKDF-SHA256 with fixed domain-separated contexts derives independent 256-bit
  subkeys for DEK wrapping, blind term indexing, source idempotency HMACs, and
  vault self-test verification.
- Each document version gets a fresh OS-CSPRNG 256-bit DEK.
- AES-256-GCM encrypts the wrapped DEK, original bytes, metadata JSON, and OCR
  text with unique 96-bit nonces and strict field-scoped AAD binding
  (schema version, document id, field name, document version).
- Every authentication, key, nonce, AAD, or framing failure maps to the fixed,
  content-free `VaultCorruptionError` with zero partial plaintext returned.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from nm_core.keychain import MASTER_KEY_BYTES

from .errors import InvalidIntakeError, VaultCorruptionError

SCHEMA_VERSION = "nm-doc-v1"
KEY_BYTES = MASTER_KEY_BYTES
NONCE_BYTES = 12
GCM_TAG_BYTES = 16
WRAPPED_DEK_BYTES = KEY_BYTES + GCM_TAG_BYTES

WRAP_KEY_CONTEXT = b"nm-documents:wrap-key:v1"
INDEX_KEY_CONTEXT = b"nm-documents:blind-index:v1"
SOURCE_KEY_CONTEXT = b"nm-documents:source-digest:v1"
SELF_TEST_KEY_CONTEXT = b"nm-documents:self-test:v1"

AAD_FIELDS = frozenset({"dek", "original", "metadata", "text", "self_test"})
DATA_FIELDS = frozenset({"original", "metadata", "text"})

_DOC_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SELF_TEST_DOC_ID = "vault"
_SELF_TEST_VERSION = 1
_SELF_TEST_PAYLOAD = b"nm-documents:self-test-ok:v1"


class DerivedKeys:
    """Domain-separated 256-bit subkeys derived via HKDF-SHA256."""

    __slots__ = ("index_key", "self_test_key", "source_key", "wrap_key")

    def __init__(
        self,
        *,
        wrap_key: bytes,
        index_key: bytes,
        source_key: bytes,
        self_test_key: bytes,
    ) -> None:
        self.wrap_key = wrap_key
        self.index_key = index_key
        self.source_key = source_key
        self.self_test_key = self_test_key

    def __repr__(self) -> str:
        return "DerivedKeys(redacted)"

    __str__ = __repr__


def _hkdf_expand(master_key: bytes, context: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=KEY_BYTES,
        salt=None,
        info=context,
    ).derive(master_key)


def derive_subkeys(master_key: bytes) -> DerivedKeys:
    """Derive independent 256-bit wrap, blind-index, source, and self-test keys."""
    if type(master_key) is not bytes or len(master_key) != KEY_BYTES:
        raise ValueError(f"master key must be exactly {KEY_BYTES} raw bytes")
    return DerivedKeys(
        wrap_key=_hkdf_expand(master_key, WRAP_KEY_CONTEXT),
        index_key=_hkdf_expand(master_key, INDEX_KEY_CONTEXT),
        source_key=_hkdf_expand(master_key, SOURCE_KEY_CONTEXT),
        self_test_key=_hkdf_expand(master_key, SELF_TEST_KEY_CONTEXT),
    )


def make_aad(
    doc_id: str,
    field: str,
    version: int,
    *,
    schema_version: str = SCHEMA_VERSION,
) -> bytes:
    """Construct injective AAD binding schema, document id, field, and version."""
    if (
        type(schema_version) is not str
        or not schema_version
        or "|" in schema_version
        or not schema_version.isascii()
    ):
        raise ValueError("invalid schema_version for AAD")
    if type(doc_id) is not str or not _DOC_ID_RE.fullmatch(doc_id):
        raise ValueError("invalid doc_id for AAD")
    if field not in AAD_FIELDS:
        raise ValueError(f"invalid AAD field: {field!r}")
    if type(version) is not int or version < 1:
        raise ValueError("version must be a positive integer")
    return f"{schema_version}|{doc_id}|{field}|{version}".encode("ascii")


@dataclass(frozen=True, slots=True)
class SealedBlob:
    """One AES-256-GCM nonce and ciphertext+tag pair."""

    nonce: bytes
    ciphertext: bytes

    def __repr__(self) -> str:
        return (
            f"SealedBlob(nonce_bytes={len(self.nonce)}, "
            f"ciphertext_bytes={len(self.ciphertext)})"
        )


@dataclass(frozen=True, slots=True)
class SealedDocument:
    """Complete encrypted envelope for one document version."""

    wrapped_dek: SealedBlob
    original: SealedBlob
    metadata: SealedBlob
    text: SealedBlob | None = None


def _encode_strict_utf8(value: str, error_code: str) -> bytes:
    """Encode a private string as strict UTF-8 without leaking it on error."""
    try:
        return value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        pass
    raise InvalidIntakeError(error_code)


def encode_metadata(metadata: dict[str, Any]) -> bytes:
    """Encode document metadata as deterministic strict UTF-8 JSON."""
    if type(metadata) is not dict:
        raise InvalidIntakeError("invalid_metadata")
    try:
        encoded = json.dumps(
            metadata, sort_keys=True, ensure_ascii=False, allow_nan=False
        )
        return encoded.encode("utf-8", errors="strict")
    except TypeError, ValueError, RecursionError:
        pass
    raise InvalidIntakeError("invalid_metadata")


def encode_text(text: str) -> bytes:
    """Encode document text as strict UTF-8."""
    if type(text) is not str:
        raise InvalidIntakeError("invalid_text")
    return _encode_strict_utf8(text, "invalid_text")


def encode_source_ref(source_ref: str) -> bytes:
    """Encode a non-empty document source reference as strict UTF-8."""
    if type(source_ref) is not str or not source_ref:
        raise InvalidIntakeError("invalid_source_ref")
    return _encode_strict_utf8(source_ref, "invalid_source_ref")


def _reject_constants(_constant: str) -> Any:
    raise ValueError("non-finite JSON constant")


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def decode_metadata(raw: bytes) -> dict[str, Any]:
    """Decode decrypted metadata bytes strictly; fail closed on corruption."""
    try:
        text = raw.decode("utf-8", errors="strict")
        parsed = json.loads(
            text,
            parse_constant=_reject_constants,
            object_pairs_hook=_unique_object_pairs,
        )
    except UnicodeDecodeError, ValueError, RecursionError:
        raise VaultCorruptionError() from None
    if type(parsed) is not dict:
        raise VaultCorruptionError()
    return parsed


def decode_text(raw: bytes) -> str:
    """Decode decrypted text bytes strictly as UTF-8; fail closed on corruption."""
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise VaultCorruptionError() from None


class VaultCipher:
    """In-memory vault crypto operations derived from one 256-bit master key."""

    __slots__ = ("_keys",)

    def __init__(self, master_key: bytes) -> None:
        self._keys = derive_subkeys(master_key)

    def __repr__(self) -> str:
        return f"VaultCipher(schema={SCHEMA_VERSION!r})"

    __str__ = __repr__

    @staticmethod
    def _encrypt(
        key: bytes,
        plaintext: bytes,
        aad: bytes,
        *,
        used_nonces: set[bytes] | None = None,
    ) -> SealedBlob:
        if type(key) is not bytes or len(key) != KEY_BYTES:
            raise ValueError(f"encryption key must be exactly {KEY_BYTES} raw bytes")
        if type(plaintext) is not bytes:
            raise TypeError("plaintext must be bytes")
        nonce = secrets.token_bytes(NONCE_BYTES)
        if used_nonces is not None:
            while nonce in used_nonces:
                nonce = secrets.token_bytes(NONCE_BYTES)
            used_nonces.add(nonce)
        ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad)
        return SealedBlob(nonce=nonce, ciphertext=ciphertext)

    @staticmethod
    def _decrypt(key: bytes, blob: SealedBlob, aad: bytes) -> bytes:
        if type(key) is not bytes or len(key) != KEY_BYTES:
            raise VaultCorruptionError()
        if (
            not isinstance(blob, SealedBlob)
            or type(blob.nonce) is not bytes
            or len(blob.nonce) != NONCE_BYTES
            or type(blob.ciphertext) is not bytes
            or len(blob.ciphertext) < GCM_TAG_BYTES
        ):
            raise VaultCorruptionError()
        try:
            return AESGCM(key).decrypt(blob.nonce, blob.ciphertext, aad)
        except InvalidTag, ValueError, TypeError:
            raise VaultCorruptionError() from None

    def wrap_key(
        self,
        dek: bytes,
        *,
        doc_id: str,
        version: int,
        used_nonces: set[bytes] | None = None,
    ) -> SealedBlob:
        if type(dek) is not bytes or len(dek) != KEY_BYTES:
            raise ValueError(f"DEK must be exactly {KEY_BYTES} raw bytes")
        aad = make_aad(doc_id, "dek", version)
        return self._encrypt(self._keys.wrap_key, dek, aad, used_nonces=used_nonces)

    def unwrap_key(self, blob: SealedBlob, *, doc_id: str, version: int) -> bytes:
        if (
            not isinstance(blob, SealedBlob)
            or type(blob.ciphertext) is not bytes
            or len(blob.ciphertext) != WRAPPED_DEK_BYTES
        ):
            raise VaultCorruptionError()
        try:
            aad = make_aad(doc_id, "dek", version)
        except ValueError:
            raise VaultCorruptionError() from None
        dek = self._decrypt(self._keys.wrap_key, blob, aad)
        if len(dek) != KEY_BYTES:
            raise VaultCorruptionError()
        return dek

    def seal_field(
        self,
        dek: bytes,
        plaintext: bytes,
        *,
        doc_id: str,
        field: str,
        version: int,
        used_nonces: set[bytes] | None = None,
    ) -> SealedBlob:
        if field not in DATA_FIELDS:
            raise ValueError(f"invalid data field: {field!r}")
        aad = make_aad(doc_id, field, version)
        return self._encrypt(dek, plaintext, aad, used_nonces=used_nonces)

    def open_field(
        self,
        dek: bytes,
        blob: SealedBlob,
        *,
        doc_id: str,
        field: str,
        version: int,
        schema_version: str = SCHEMA_VERSION,
    ) -> bytes:
        if field not in DATA_FIELDS:
            raise VaultCorruptionError()
        try:
            aad = make_aad(doc_id, field, version, schema_version=schema_version)
        except ValueError:
            raise VaultCorruptionError() from None
        return self._decrypt(dek, blob, aad)

    def seal_document(
        self,
        *,
        doc_id: str,
        version: int,
        original: bytes,
        metadata: dict[str, Any],
        text: str | None = None,
    ) -> SealedDocument:
        """Seal all fields of one document version under a fresh random 256-bit DEK."""
        metadata_bytes = encode_metadata(metadata)
        text_bytes = encode_text(text) if text is not None else None
        dek = secrets.token_bytes(KEY_BYTES)
        used_nonces: set[bytes] = set()
        wrapped_dek = self.wrap_key(
            dek, doc_id=doc_id, version=version, used_nonces=used_nonces
        )
        sealed_original = self.seal_field(
            dek,
            original,
            doc_id=doc_id,
            field="original",
            version=version,
            used_nonces=used_nonces,
        )
        sealed_metadata = self.seal_field(
            dek,
            metadata_bytes,
            doc_id=doc_id,
            field="metadata",
            version=version,
            used_nonces=used_nonces,
        )
        sealed_text = (
            self.seal_field(
                dek,
                text_bytes,
                doc_id=doc_id,
                field="text",
                version=version,
                used_nonces=used_nonces,
            )
            if text_bytes is not None
            else None
        )
        return SealedDocument(
            wrapped_dek=wrapped_dek,
            original=sealed_original,
            metadata=sealed_metadata,
            text=sealed_text,
        )

    def open_document(
        self,
        sealed: SealedDocument,
        *,
        doc_id: str,
        version: int,
    ) -> tuple[bytes, dict[str, Any], str | None]:
        """Decrypt and validate every field atomically; fail closed on any error."""
        dek = self.unwrap_key(sealed.wrapped_dek, doc_id=doc_id, version=version)
        original = self.open_field(
            dek, sealed.original, doc_id=doc_id, field="original", version=version
        )
        metadata_raw = self.open_field(
            dek, sealed.metadata, doc_id=doc_id, field="metadata", version=version
        )
        metadata = decode_metadata(metadata_raw)
        text: str | None = None
        if sealed.text is not None:
            text_raw = self.open_field(
                dek, sealed.text, doc_id=doc_id, field="text", version=version
            )
            text = decode_text(text_raw)
        return original, metadata, text

    def source_digest(self, source_kind: str, source_ref: str) -> bytes:
        """Compute keyed HMAC-SHA256 idempotency digest for a document source reference."""
        if (
            type(source_kind) is not str
            or not source_kind
            or "|" in source_kind
            or not source_kind.isascii()
        ):
            raise InvalidIntakeError("invalid_source_kind")
        source_ref_bytes = encode_source_ref(source_ref)
        prefix = f"{SCHEMA_VERSION}|{source_kind}|".encode("ascii")
        return hmac.new(
            self._keys.source_key, prefix + source_ref_bytes, hashlib.sha256
        ).digest()

    def blind_term_digest(self, normalized_term: str) -> bytes:
        """Compute keyed HMAC-SHA256 blind-index digest for a normalized search term."""
        if type(normalized_term) is not str or not normalized_term:
            raise ValueError("normalized_term must be a non-empty string")
        try:
            term_bytes = normalized_term.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            pass
        else:
            return hmac.new(
                self._keys.index_key,
                term_bytes,
                hashlib.sha256,
            ).digest()
        raise ValueError("normalized_term must be valid UTF-8")

    def seal_self_test(self) -> SealedBlob:
        """Encrypt the small non-sensitive self-test record bound to this vault key."""
        aad = make_aad(_SELF_TEST_DOC_ID, "self_test", _SELF_TEST_VERSION)
        return self._encrypt(self._keys.self_test_key, _SELF_TEST_PAYLOAD, aad)

    def verify_self_test(self, blob: SealedBlob) -> None:
        """Verify the vault self-test record; fail closed on key or tag mismatch."""
        aad = make_aad(_SELF_TEST_DOC_ID, "self_test", _SELF_TEST_VERSION)
        plaintext = self._decrypt(self._keys.self_test_key, blob, aad)
        if not hmac.compare_digest(plaintext, _SELF_TEST_PAYLOAD):
            raise VaultCorruptionError()
