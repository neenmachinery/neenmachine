"""Focused security, crypto, storage, health, and backup tests for NM-268 S1a.

All tests use deterministic or random in-memory fake keys and isolated scratch
directories; they never touch macOS login Keychain or live service state.
"""

from __future__ import annotations

import io
import logging
import os
import secrets
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import nm_svc_documents
import nm_svc_documents.app as docs_app
import nm_svc_documents.errors as docs_errors
import nm_svc_documents.key_cli as docs_key_cli
import nm_svc_documents.keychain as docs_keychain
import nm_svc_documents.keys as docs_keys
import nm_svc_documents.lifecycle as docs_lifecycle
import nm_svc_documents.ocr as docs_ocr
import nm_svc_documents.ocr_worker as docs_ocr_worker
import nm_svc_documents.store as docs_store
import nm_svc_documents.vault as docs_vault
import pytest
from fastapi.testclient import TestClient
from nm_core import backup
from nm_core.config import data_dir
from nm_core.errors import SafeError
from nm_core.keychain import KeyLoadResult, UnsupportedPlatformKeyAdapter
from nm_core.manifest import discover
from nm_svc_documents import (
    MAX_DOCUMENT_BYTES,
    SCHEMA_VERSION,
    DocumentNotFoundError,
    DocumentStore,
    InMemoryKeyAdapter,
    InvalidIntakeError,
    SealedBlob,
    VaultCipher,
    VaultCorruptionError,
    VaultError,
    VaultNotReadyError,
    VersionConflictError,
    derive_subkeys,
    make_aad,
)

WORKTREE_ROOT = Path(__file__).resolve().parents[3]
DOCUMENTS_SRC = WORKTREE_ROOT / "services" / "documents" / "src" / "nm_svc_documents"

CANARY_ORIGINAL = (
    b"%PDF-1.4\n% SYNTHETIC-ORIGINAL-BINARY-CANARY-9911-DO-NOT-LEAK\n%%EOF\n"
)
CANARY_FILENAME = "canary_passport_scan_2029.pdf"
CANARY_DISPLAY = "Synthetic-Passport-Canary-2029"
CANARY_TEXT = "SYNTHETIC PASSPORT NOTICE EXPIRY DATE 2029-08-15 CANARYOCRTOKENXYZ"
CANARY_SOURCE_REF = "imsg-canary-external-id-7744"
CANARY_METADATA = {
    "display_name": CANARY_DISPLAY,
    "original_filename": CANARY_FILENAME,
    "category": "passport",
    "expiry_date": "2029-08-15",
    "tags": ["travel-canary-tag"],
}
ALL_CANARIES = (
    b"SYNTHETIC-ORIGINAL-BINARY-CANARY-9911",
    CANARY_FILENAME.encode("utf-8"),
    CANARY_DISPLAY.encode("utf-8"),
    b"CANARYOCRTOKENXYZ",
    b"2029-08-15",
    b"travel-canary-tag",
    CANARY_SOURCE_REF.encode("utf-8"),
)


class UnreadSentinelStream:
    """Stream that proves intake rejected before touching or reading body bytes."""

    def __init__(self, payload: bytes = CANARY_ORIGINAL) -> None:
        self._payload = payload
        self.read_calls = 0

    def read(self, size: int = -1) -> bytes:
        self.read_calls += 1
        raise AssertionError("body stream must never be read while vault is not ready")


def _checkpoint_and_read_all_db_bytes(db_path: Path) -> bytes:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    blobs = bytearray()
    for sibling in sorted(db_path.parent.iterdir()):
        if sibling.is_file():
            blobs.extend(sibling.read_bytes())
    return bytes(blobs)


def _assert_no_canaries(raw: bytes, extra: tuple[bytes, ...] = ()) -> None:
    lowered = raw.lower()
    for needle in (*ALL_CANARIES, *extra):
        assert needle not in raw, f"raw bytes leaked canary: {needle!r}"
        assert needle.lower() not in lowered, (
            f"raw bytes leaked case-folded canary: {needle!r}"
        )


def _make_ready_store(
    seed: bytes = b"s1a-deterministic-master-key",
    *,
    db_path: Path | None = None,
) -> tuple[DocumentStore, InMemoryKeyAdapter]:
    adapter = InMemoryKeyAdapter.from_seed(seed)
    store = DocumentStore(key_adapter=adapter, db_path=db_path)
    store.initialize()
    store.acknowledge_recovery()
    return store, adapter


# ---------------------------------------------------------------------------
# 1. Worktree import proof and key redaction hygiene
# ---------------------------------------------------------------------------


def test_imports_resolve_to_this_worktree():
    for module in (
        nm_svc_documents,
        docs_app,
        docs_errors,
        docs_key_cli,
        docs_keychain,
        docs_keys,
        docs_lifecycle,
        docs_ocr,
        docs_ocr_worker,
        docs_store,
        docs_vault,
    ):
        assert module.__file__ is not None
        resolved = Path(module.__file__).resolve()
        assert resolved.is_relative_to(DOCUMENTS_SRC), (
            f"{module.__name__} loaded from unexpected path: {resolved}"
        )


def test_key_bearing_objects_never_expose_key_material_in_repr_or_str():
    raw_key = b"K" * 32
    hex_key = raw_key.hex()
    result = KeyLoadResult("ok", raw_key)
    adapter = InMemoryKeyAdapter.from_key(raw_key)
    derived = derive_subkeys(raw_key)
    cipher = VaultCipher(raw_key)
    sealed = cipher.seal_document(
        doc_id="doc_0123456789abcdef0123456789abcdef",
        version=1,
        original=CANARY_ORIGINAL,
        metadata=CANARY_METADATA,
        text=CANARY_TEXT,
    )

    for obj in (
        result,
        adapter,
        derived,
        cipher,
        sealed.wrapped_dek,
        sealed.original,
        sealed.metadata,
        sealed.text,
    ):
        rendered = f"{obj!r} {obj!s}"
        assert "KKKKKKKK" not in rendered
        assert hex_key not in rendered
        for subkey in (
            derived.wrap_key,
            derived.index_key,
            derived.source_key,
            derived.self_test_key,
        ):
            assert subkey.hex() not in rendered


# ---------------------------------------------------------------------------
# 2. HKDF domain separation, random per-doc DEK, unique 96-bit nonces
# ---------------------------------------------------------------------------


def test_hkdf_derives_distinct_wrap_index_source_and_self_test_keys():
    master = secrets.token_bytes(32)
    other_master = secrets.token_bytes(32)

    subkeys = derive_subkeys(master)
    subkeys_repeat = derive_subkeys(master)
    other_subkeys = derive_subkeys(other_master)

    keys_list = [
        master,
        subkeys.wrap_key,
        subkeys.index_key,
        subkeys.source_key,
        subkeys.self_test_key,
    ]
    assert all(type(k) is bytes and len(k) == 32 for k in keys_list)
    assert len(set(keys_list)) == len(keys_list)

    # Deterministic for identical master key; distinct across master keys.
    assert subkeys.wrap_key == subkeys_repeat.wrap_key
    assert subkeys.index_key == subkeys_repeat.index_key
    assert subkeys.source_key == subkeys_repeat.source_key
    assert subkeys.self_test_key == subkeys_repeat.self_test_key
    assert subkeys.wrap_key != other_subkeys.wrap_key
    assert subkeys.index_key != other_subkeys.index_key
    assert subkeys.source_key != other_subkeys.source_key

    cipher = VaultCipher(master)
    assert cipher.source_digest("web", "same-token") != cipher.source_digest(
        "imessage", "same-token"
    )
    assert cipher.source_digest("web", "passport") != cipher.blind_term_digest(
        "passport"
    )


def test_each_sealed_document_uses_fresh_random_dek_and_unique_96bit_nonces():
    cipher = VaultCipher(secrets.token_bytes(32))
    doc_a = "doc_" + "a" * 32
    doc_b = "doc_" + "b" * 32

    sealed_a = cipher.seal_document(
        doc_id=doc_a,
        version=1,
        original=CANARY_ORIGINAL,
        metadata=CANARY_METADATA,
        text=CANARY_TEXT,
    )
    sealed_b = cipher.seal_document(
        doc_id=doc_b,
        version=1,
        original=CANARY_ORIGINAL,
        metadata=CANARY_METADATA,
        text=CANARY_TEXT,
    )

    dek_a = cipher.unwrap_key(sealed_a.wrapped_dek, doc_id=doc_a, version=1)
    dek_b = cipher.unwrap_key(sealed_b.wrapped_dek, doc_id=doc_b, version=1)
    assert len(dek_a) == 32 and len(dek_b) == 32
    assert dek_a != dek_b

    nonces = [
        sealed_a.wrapped_dek.nonce,
        sealed_a.original.nonce,
        sealed_a.metadata.nonce,
        sealed_a.text.nonce,
        sealed_b.wrapped_dek.nonce,
        sealed_b.original.nonce,
        sealed_b.metadata.nonce,
        sealed_b.text.nonce,
    ]
    assert all(len(n) == 12 for n in nonces)
    assert len(set(nonces)) == len(nonces)
    assert sealed_a.original.ciphertext != sealed_b.original.ciphertext
    assert sealed_a.metadata.ciphertext != sealed_b.metadata.ciphertext
    assert sealed_a.text.ciphertext != sealed_b.text.ciphertext


# ---------------------------------------------------------------------------
# 3. Roundtrip, raw DB leak scan, no plaintext temp/sidecar/log
# ---------------------------------------------------------------------------


def test_roundtrip_update_and_raw_db_contains_no_plaintext_or_sidecars(
    tmp_path, monkeypatch, caplog
):
    isolated_tmp = tmp_path / "tmpdir"
    isolated_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(isolated_tmp))

    store, _ = _make_ready_store(b"roundtrip-key-seed")
    caplog.set_level(logging.DEBUG)

    receipt = store.ingest(
        io.BytesIO(CANARY_ORIGINAL),
        mime="application/pdf",
        source_kind="imessage",
        source_ref=CANARY_SOURCE_REF,
        metadata=CANARY_METADATA,
        text=CANARY_TEXT,
    )
    assert receipt.created is True
    assert receipt.state == "processing"
    assert receipt.version == 1
    assert receipt.id.startswith("doc_")

    opened = store.open_document(receipt.id)
    assert opened.summary.id == receipt.id
    assert opened.summary.state == "processing"
    assert opened.summary.review_state == "none"
    assert opened.summary.version == 1
    assert opened.summary.source_kind == "imessage"
    assert opened.summary.mime == "application/pdf"
    assert opened.original == CANARY_ORIGINAL
    assert opened.metadata == CANARY_METADATA
    assert opened.text == CANARY_TEXT

    assert store.open_original(receipt.id) == CANARY_ORIGINAL
    assert store.open_metadata(receipt.id) == CANARY_METADATA
    assert store.open_text(receipt.id) == CANARY_TEXT

    # Versioned update re-seals with a fresh DEK and bumps version; stale version conflicts.
    updated_meta = {**CANARY_METADATA, "display_name": "Updated-Passport-Canary-2030"}
    updated_text = CANARY_TEXT + " SECONDVERSIONCANARY"
    updated = store.update_content(
        receipt.id,
        expected_version=1,
        metadata=updated_meta,
        text=updated_text,
        state="ready",
        review_state="reviewed",
    )
    assert updated.version == 2
    assert updated.state == "ready"
    assert updated.review_state == "reviewed"
    with pytest.raises(VersionConflictError) as conflict:
        store.update_content(receipt.id, expected_version=1, state="needs_review")
    assert str(conflict.value) == "version_conflict"

    # last_error_code accepts only fixed snake_case codes, never free-form content.
    with pytest.raises(ValueError):
        store.update_content(
            receipt.id,
            expected_version=2,
            last_error_code="contains plaintext filename.pdf",
        )

    reopened = store.open_document(receipt.id)
    assert reopened.summary.version == 2
    assert reopened.original == CANARY_ORIGINAL
    assert reopened.metadata == updated_meta
    assert reopened.text == updated_text

    # Zero temp files created in isolated TMPDIR.
    assert list(isolated_tmp.iterdir()) == []

    # Only documents.db (and standard SQLite journal files if present); zero sidecars.
    docs_dir = data_dir() / "documents"
    files = {p.name for p in docs_dir.iterdir()}
    assert "documents.db" in files
    assert files <= {"documents.db", "documents.db-wal", "documents.db-shm"}

    # Raw SQLite file bytes contain zero plaintext canaries or filenames.
    raw_bytes = _checkpoint_and_read_all_db_bytes(docs_dir / "documents.db")
    _assert_no_canaries(
        raw_bytes,
        extra=(b"Updated-Passport-Canary-2030", b"SECONDVERSIONCANARY"),
    )

    # Logs contain zero plaintext, filenames, source_ref, or key data.
    combined_logs = "\n".join(record.getMessage() for record in caplog.records).encode(
        "utf-8"
    )
    _assert_no_canaries(
        combined_logs,
        extra=(
            b"Updated-Passport-Canary-2030",
            b"SECONDVERSIONCANARY",
            b"roundtrip-key-seed",
        ),
    )


# ---------------------------------------------------------------------------
# 4. Fail-closed tamper matrix: wrong key, tag, ciphertext, nonce, AAD
# ---------------------------------------------------------------------------


def _flip_byte(data: bytes, index: int) -> bytes:
    mutated = bytearray(data)
    mutated[index] ^= 0x01
    return bytes(mutated)


def test_vault_cipher_fails_closed_on_wrong_key_tag_nonce_and_every_aad_part():
    right = VaultCipher(secrets.token_bytes(32))
    wrong = VaultCipher(secrets.token_bytes(32))
    doc_id = "doc_" + "1" * 32
    version = 1

    sealed = right.seal_document(
        doc_id=doc_id,
        version=version,
        original=CANARY_ORIGINAL,
        metadata=CANARY_METADATA,
        text=CANARY_TEXT,
    )
    dek = right.unwrap_key(sealed.wrapped_dek, doc_id=doc_id, version=version)

    # Wrong master key
    with pytest.raises(VaultCorruptionError) as exc:
        wrong.open_document(sealed, doc_id=doc_id, version=version)
    assert str(exc.value) == "vault_corrupted"
    assert exc.value.args == ("vault_corrupted",)

    # Every field's ciphertext byte, GCM auth tag byte, and 96-bit nonce bit-flip
    for field_name in ("wrapped_dek", "original", "metadata", "text"):
        blob: SealedBlob = getattr(sealed, field_name)
        for bad_blob in (
            SealedBlob(blob.nonce, _flip_byte(blob.ciphertext, 0)),
            SealedBlob(blob.nonce, _flip_byte(blob.ciphertext, -1)),
            SealedBlob(_flip_byte(blob.nonce, 0), blob.ciphertext),
            SealedBlob(blob.nonce[:-1], blob.ciphertext),
            SealedBlob(blob.nonce, blob.ciphertext[:15]),
        ):
            tampered = sealed.__class__(
                wrapped_dek=bad_blob
                if field_name == "wrapped_dek"
                else sealed.wrapped_dek,
                original=bad_blob if field_name == "original" else sealed.original,
                metadata=bad_blob if field_name == "metadata" else sealed.metadata,
                text=bad_blob if field_name == "text" else sealed.text,
            )
            with pytest.raises(VaultCorruptionError) as exc:
                right.open_document(tampered, doc_id=doc_id, version=version)
            assert str(exc.value) == "vault_corrupted"

    # Mismatched AAD across every AAD component: schema_version, doc_id, field, version
    for field_name in ("original", "metadata", "text"):
        blob = getattr(sealed, field_name)
        other_field = "text" if field_name != "text" else "metadata"
        aad_cases = [
            {
                "doc_id": doc_id,
                "field": field_name,
                "version": version,
                "schema_version": "nm-doc-v2",
            },
            {"doc_id": "doc_" + "9" * 32, "field": field_name, "version": version},
            {"doc_id": doc_id, "field": other_field, "version": version},
            {"doc_id": doc_id, "field": field_name, "version": version + 1},
        ]
        for kwargs in aad_cases:
            with pytest.raises(VaultCorruptionError) as exc:
                right.open_field(dek, blob, **kwargs)
            assert str(exc.value) == "vault_corrupted"

    # Wrapped DEK AAD mismatch: wrong doc_id and wrong version
    with pytest.raises(VaultCorruptionError):
        right.unwrap_key(sealed.wrapped_dek, doc_id="doc_" + "9" * 32, version=version)
    with pytest.raises(VaultCorruptionError):
        right.unwrap_key(sealed.wrapped_dek, doc_id=doc_id, version=version + 1)

    # AAD rejects bool-as-int version and delimiter injection
    with pytest.raises(ValueError):
        make_aad(doc_id, "original", True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        make_aad("doc|injected", "original", 1)
    with pytest.raises(ValueError):
        make_aad(doc_id, "unknown", 1)


@pytest.mark.parametrize(
    "tamper_kind",
    [
        "wrong_key",
        "wrapped_dek_tag",
        "wrap_nonce",
        "original_ciphertext",
        "original_tag",
        "original_nonce",
        "metadata_ciphertext",
        "metadata_tag",
        "metadata_nonce",
        "text_ciphertext",
        "text_tag",
        "text_nonce",
        "cross_field_swap",
        "version_aad_bump",
        "version_rollback_field",
        "cross_doc_transplant",
        "ciphertext_size_mismatch",
        "corrupt_metadata_json",
        "corrupt_text_utf8",
        "half_null_text",
    ],
)
def test_store_fails_closed_on_sqlite_tampering_with_no_partial_plaintext(
    tamper_kind: str,
):
    store, _ = _make_ready_store(b"sqlite-tamper-right-key")
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata=CANARY_METADATA,
        text=CANARY_TEXT,
    )
    doc_id = receipt.id
    db_path = data_dir() / "documents" / "documents.db"

    def _read_row(target_id: str) -> sqlite3.Row:
        with closing(sqlite3.connect(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM documents WHERE id = ?", (target_id,)
            ).fetchone()
            assert row is not None
            return row

    def _update_col(target_id: str, column: str, value: object) -> None:
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                f"UPDATE documents SET {column} = ? WHERE id = ?",
                (value, target_id),
            )
            conn.commit()

    reader = store
    if tamper_kind == "wrong_key":
        reader = DocumentStore(
            key_adapter=InMemoryKeyAdapter.from_seed(b"sqlite-tamper-wrong-key")
        )
        reader.initialize()
        assert reader.health() == {"status": "ok", "readiness": "key_unavailable"}
        with pytest.raises(VaultCorruptionError):
            reader.verify_self_test()
    elif tamper_kind == "wrapped_dek_tag":
        row = _read_row(doc_id)
        _update_col(doc_id, "wrapped_dek", _flip_byte(row["wrapped_dek"], -1))
    elif tamper_kind == "wrap_nonce":
        row = _read_row(doc_id)
        _update_col(doc_id, "wrap_nonce", _flip_byte(row["wrap_nonce"], 0))
    elif tamper_kind == "original_ciphertext":
        row = _read_row(doc_id)
        _update_col(
            doc_id, "original_ciphertext", _flip_byte(row["original_ciphertext"], 0)
        )
    elif tamper_kind == "original_tag":
        row = _read_row(doc_id)
        _update_col(
            doc_id, "original_ciphertext", _flip_byte(row["original_ciphertext"], -1)
        )
    elif tamper_kind == "original_nonce":
        row = _read_row(doc_id)
        _update_col(doc_id, "original_nonce", _flip_byte(row["original_nonce"], 0))
    elif tamper_kind == "metadata_ciphertext":
        row = _read_row(doc_id)
        _update_col(
            doc_id, "metadata_ciphertext", _flip_byte(row["metadata_ciphertext"], 0)
        )
    elif tamper_kind == "metadata_tag":
        row = _read_row(doc_id)
        _update_col(
            doc_id, "metadata_ciphertext", _flip_byte(row["metadata_ciphertext"], -1)
        )
    elif tamper_kind == "metadata_nonce":
        row = _read_row(doc_id)
        _update_col(doc_id, "metadata_nonce", _flip_byte(row["metadata_nonce"], 0))
    elif tamper_kind == "text_ciphertext":
        row = _read_row(doc_id)
        _update_col(doc_id, "text_ciphertext", _flip_byte(row["text_ciphertext"], 0))
    elif tamper_kind == "text_tag":
        row = _read_row(doc_id)
        _update_col(doc_id, "text_ciphertext", _flip_byte(row["text_ciphertext"], -1))
    elif tamper_kind == "text_nonce":
        row = _read_row(doc_id)
        _update_col(doc_id, "text_nonce", _flip_byte(row["text_nonce"], 0))
    elif tamper_kind == "cross_field_swap":
        row = _read_row(doc_id)
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "UPDATE documents SET text_nonce = ?, text_ciphertext = ? WHERE id = ?",
                (row["metadata_nonce"], row["metadata_ciphertext"], doc_id),
            )
            conn.commit()
    elif tamper_kind == "version_aad_bump":
        _update_col(doc_id, "version", 2)
    elif tamper_kind == "version_rollback_field":
        v1 = _read_row(doc_id)
        store.update_content(
            doc_id, expected_version=1, metadata={"display_name": "v2"}
        )
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "UPDATE documents SET metadata_nonce = ?, metadata_ciphertext = ? "
                "WHERE id = ?",
                (v1["metadata_nonce"], v1["metadata_ciphertext"], doc_id),
            )
            conn.commit()
    elif tamper_kind == "cross_doc_transplant":
        other = store.ingest(
            b"%PDF-1.4\n% OTHER-DOC\n%%EOF\n",
            mime="application/pdf",
            source_kind="web",
            metadata={"display_name": "other"},
            text="other text",
        )
        other_row = _read_row(other.id)
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "UPDATE documents SET "
                "ciphertext_size = ?, wrapped_dek = ?, wrap_nonce = ?, "
                "original_nonce = ?, original_ciphertext = ?, "
                "metadata_nonce = ?, metadata_ciphertext = ?, "
                "text_nonce = ?, text_ciphertext = ? "
                "WHERE id = ?",
                (
                    other_row["ciphertext_size"],
                    other_row["wrapped_dek"],
                    other_row["wrap_nonce"],
                    other_row["original_nonce"],
                    other_row["original_ciphertext"],
                    other_row["metadata_nonce"],
                    other_row["metadata_ciphertext"],
                    other_row["text_nonce"],
                    other_row["text_ciphertext"],
                    doc_id,
                ),
            )
            conn.commit()
    elif tamper_kind == "ciphertext_size_mismatch":
        row = _read_row(doc_id)
        _update_col(doc_id, "ciphertext_size", row["ciphertext_size"] + 1)
    elif tamper_kind == "corrupt_metadata_json":
        row = _read_row(doc_id)
        cipher = VaultCipher(
            InMemoryKeyAdapter.from_seed(b"sqlite-tamper-right-key")
            .load_master_key()
            .master_key
        )
        dek = cipher.unwrap_key(
            SealedBlob(row["wrap_nonce"], row["wrapped_dek"]),
            doc_id=doc_id,
            version=row["version"],
        )
        bad_meta = cipher.seal_field(
            dek, b"not-json-{", doc_id=doc_id, field="metadata", version=row["version"]
        )
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "UPDATE documents SET metadata_nonce = ?, metadata_ciphertext = ? "
                "WHERE id = ?",
                (bad_meta.nonce, bad_meta.ciphertext, doc_id),
            )
            conn.commit()
    elif tamper_kind == "corrupt_text_utf8":
        row = _read_row(doc_id)
        cipher = VaultCipher(
            InMemoryKeyAdapter.from_seed(b"sqlite-tamper-right-key")
            .load_master_key()
            .master_key
        )
        dek = cipher.unwrap_key(
            SealedBlob(row["wrap_nonce"], row["wrapped_dek"]),
            doc_id=doc_id,
            version=row["version"],
        )
        bad_text = cipher.seal_field(
            dek, b"\xff\xfe\xfd", doc_id=doc_id, field="text", version=row["version"]
        )
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "UPDATE documents SET text_nonce = ?, text_ciphertext = ? WHERE id = ?",
                (bad_text.nonce, bad_text.ciphertext, doc_id),
            )
            conn.commit()
    elif tamper_kind == "half_null_text":
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("PRAGMA ignore_check_constraints = ON")
            conn.execute(
                "UPDATE documents SET text_nonce = NULL WHERE id = ?", (doc_id,)
            )
            conn.commit()

    # Whole-document open MUST fail closed with fixed content-free error and no partial plaintext.
    result = None
    with pytest.raises(VaultCorruptionError) as exc:
        result = reader.open_document(doc_id)
    assert result is None
    assert str(exc.value) == "vault_corrupted"
    assert exc.value.args == ("vault_corrupted",)

    # Field-specific openers MUST also fail closed for the tampered field or DEK.
    if tamper_kind in {
        "wrong_key",
        "wrapped_dek_tag",
        "wrap_nonce",
        "version_aad_bump",
        "cross_doc_transplant",
        "ciphertext_size_mismatch",
        "half_null_text",
    }:
        for opener in (reader.open_original, reader.open_metadata, reader.open_text):
            with pytest.raises(VaultCorruptionError) as field_exc:
                opener(doc_id)
            assert str(field_exc.value) == "vault_corrupted"
    elif tamper_kind.startswith("original_"):
        with pytest.raises(VaultCorruptionError):
            reader.open_original(doc_id)
    elif tamper_kind.startswith("metadata_") or tamper_kind in {
        "version_rollback_field",
        "corrupt_metadata_json",
    }:
        with pytest.raises(VaultCorruptionError):
            reader.open_metadata(doc_id)
    elif tamper_kind.startswith("text_") or tamper_kind in {
        "cross_field_swap",
        "corrupt_text_utf8",
    }:
        with pytest.raises(VaultCorruptionError):
            reader.open_text(doc_id)


# ---------------------------------------------------------------------------
# 5. Duplicate source idempotency & atomic processing job commit
# ---------------------------------------------------------------------------


def test_duplicate_source_idempotency_returns_same_id_and_keeps_one_job():
    store, _ = _make_ready_store(b"idempotency-seed")

    first = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="imessage",
        source_ref=CANARY_SOURCE_REF,
        metadata=CANARY_METADATA,
    )
    second = store.ingest(
        b"%PDF-1.4\n% DIFFERENT-RETRY-BODY\n%%EOF\n",
        mime="application/pdf",
        source_kind="imessage",
        source_ref=CANARY_SOURCE_REF,
        metadata={"display_name": "retry-ignored"},
    )
    assert first.created is True
    assert second.created is False
    assert second.id == first.id
    assert second.state == "processing"
    assert second.version == 1

    # Different source_kind with the same external ref is domain-separated.
    web_doc = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        source_ref=CANARY_SOURCE_REF,
        metadata=CANARY_METADATA,
    )
    assert web_doc.created is True
    assert web_doc.id != first.id

    # Original encrypted payload is preserved on duplicate retry.
    assert store.open_original(first.id) == CANARY_ORIGINAL
    assert store.open_metadata(first.id) == CANARY_METADATA

    db_path = data_dir() / "documents" / "documents.db"
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone() == (2,)
        assert conn.execute("SELECT COUNT(*) FROM document_jobs").fetchone() == (2,)

    raw = _checkpoint_and_read_all_db_bytes(db_path)
    assert CANARY_SOURCE_REF.encode("utf-8") not in raw


def test_processing_job_is_atomic_with_encrypted_document_row():
    store, _ = _make_ready_store(b"atomic-job-seed")
    db_path = data_dir() / "documents" / "documents.db"

    # Positive path: encrypted document row and pending job commit together.
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="image/png",
        source_kind="web",
        metadata={"display_name": "atomic-ok"},
    )
    job = store.get_job(receipt.id)
    assert job is not None
    assert job.document_id == receipt.id
    assert job.state == "pending"
    assert job.attempts == 0
    assert job.started_at is None

    # Failure injection on document_jobs MUST roll back the encrypted documents insert too.
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            """
            CREATE TRIGGER fail_next_job_insert
            BEFORE INSERT ON document_jobs
            BEGIN
                SELECT RAISE(ABORT, 'synthetic job insert failure');
            END
            """
        )
        conn.commit()

    with pytest.raises(sqlite3.IntegrityError, match="synthetic job insert failure"):
        store.ingest(
            b"SECOND-DOC-SHOULD-ROLLBACK-CANARY",
            mime="image/png",
            source_kind="web",
            source_ref="rollback-ref-1",
            metadata={"display_name": "should-not-exist"},
        )

    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone() == (1,)
        assert conn.execute("SELECT COUNT(*) FROM document_jobs").fetchone() == (1,)
        # Verify required schema tables exist (skeletons for later slices).
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert {
            "vault_state",
            "documents",
            "document_terms",
            "document_jobs",
            "reminder_receipts",
        } <= tables


# ---------------------------------------------------------------------------
# 6. Pre-ack / unavailable rejection WITHOUT reading or persisting body
# ---------------------------------------------------------------------------


def test_intake_before_ack_or_key_rejects_without_reading_or_persisting_body():
    # Case A: missing key (no key, no ack).
    store_unconfigured = DocumentStore(key_adapter=InMemoryKeyAdapter())
    store_unconfigured.initialize()
    assert store_unconfigured.health() == {
        "status": "ok",
        "readiness": "setup_required",
    }
    sentinel_a = UnreadSentinelStream()
    with pytest.raises(VaultNotReadyError) as exc_a:
        store_unconfigured.ingest(
            sentinel_a,
            mime="application/pdf",
            source_kind="web",
            metadata=CANARY_METADATA,
        )
    assert str(exc_a.value) == "setup_required"
    assert sentinel_a.read_calls == 0

    # Cannot acknowledge recovery without a loaded master key.
    with pytest.raises(VaultNotReadyError) as ack_err:
        store_unconfigured.acknowledge_recovery()
    assert str(ack_err.value) == "key_unavailable"

    # Case B: key is loaded in memory, but recovery copy is NOT acknowledged yet.
    adapter_b = InMemoryKeyAdapter.from_seed(b"pre-ack-seed")
    store_pre_ack = DocumentStore(key_adapter=adapter_b)
    store_pre_ack.initialize()
    assert store_pre_ack.recovery_acknowledged() is False
    assert store_pre_ack.health() == {"status": "ok", "readiness": "setup_required"}

    sentinel_b = UnreadSentinelStream()
    with pytest.raises(VaultNotReadyError) as exc_b:
        store_pre_ack.ingest(
            sentinel_b,
            mime="application/pdf",
            source_kind="imessage",
            source_ref=CANARY_SOURCE_REF,
            metadata=CANARY_METADATA,
        )
    assert str(exc_b.value) == "setup_required"
    assert sentinel_b.read_calls == 0

    # Case C: locked keychain adapter.
    store_locked = DocumentStore(
        key_adapter=InMemoryKeyAdapter.unavailable("keychain_locked")
    )
    store_locked.initialize()
    assert store_locked.health() == {"status": "ok", "readiness": "key_unavailable"}
    sentinel_c = UnreadSentinelStream()
    with pytest.raises(VaultNotReadyError) as exc_c:
        store_locked.ingest(sentinel_c, mime="application/pdf", source_kind="web")
    assert str(exc_c.value) == "key_unavailable"
    assert sentinel_c.read_calls == 0

    # DB has zero persisted documents/jobs and zero canary bytes.
    db_path = data_dir() / "documents" / "documents.db"
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM document_jobs").fetchone() == (0,)
    _assert_no_canaries(_checkpoint_and_read_all_db_bytes(db_path))

    # Case D: after ack, locked or wrong key STILL rejects unread before touching stream.
    store_pre_ack.acknowledge_recovery()
    assert store_pre_ack.health() == {"status": "ok", "readiness": "ready"}

    adapter_b.set_unavailable("keychain_locked")
    store_pre_ack.reload_key()
    assert store_pre_ack.health() == {"status": "ok", "readiness": "key_unavailable"}
    sentinel_d = UnreadSentinelStream()
    with pytest.raises(VaultNotReadyError) as exc_d:
        store_pre_ack.ingest(sentinel_d, mime="application/pdf", source_kind="web")
    assert str(exc_d.value) == "key_unavailable"
    assert sentinel_d.read_calls == 0

    store_wrong = DocumentStore(
        key_adapter=InMemoryKeyAdapter.from_seed(b"different-wrong-key")
    )
    store_wrong.initialize()
    assert store_wrong.health() == {"status": "ok", "readiness": "key_unavailable"}
    sentinel_e = UnreadSentinelStream()
    with pytest.raises(VaultNotReadyError) as exc_e:
        store_wrong.ingest(sentinel_e, mime="application/pdf", source_kind="web")
    assert str(exc_e.value) == "key_unavailable"
    assert sentinel_e.read_calls == 0


def test_intake_validation_and_size_cap(tmp_path, monkeypatch):
    isolated_tmp = tmp_path / "tmpdir-caps"
    isolated_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(isolated_tmp))

    store, _ = _make_ready_store(b"caps-seed")

    sentinel = UnreadSentinelStream()
    with pytest.raises(InvalidIntakeError) as bad_mime:
        store.ingest(sentinel, mime="text/plain", source_kind="web")
    assert str(bad_mime.value) == "unsupported_mime"
    assert sentinel.read_calls == 0

    with pytest.raises(InvalidIntakeError) as bad_src:
        store.ingest(sentinel, mime="application/pdf", source_kind="email")  # type: ignore[arg-type]
    assert str(bad_src.value) == "invalid_source_kind"
    assert sentinel.read_calls == 0

    with pytest.raises(InvalidIntakeError) as empty:
        store.ingest(io.BytesIO(b""), mime="application/pdf", source_kind="web")
    assert str(empty.value) == "empty_document"

    class OversizedStream:
        def __init__(self) -> None:
            self.sent = 0

        def read(self, size: int = 65536) -> bytes:
            chunk = b"X" * min(size, 65536)
            self.sent += len(chunk)
            return chunk

    stream = OversizedStream()
    with pytest.raises(InvalidIntakeError) as too_large:
        store.ingest(stream, mime="application/pdf", source_kind="web")
    assert str(too_large.value) == "file_too_large"
    assert stream.sent == MAX_DOCUMENT_BYTES + 1
    assert list(isolated_tmp.iterdir()) == []

    with pytest.raises(DocumentNotFoundError) as missing:
        store.open_document("doc_" + "f" * 32)
    assert str(missing.value) == "document_not_found"


def _assert_fixed_safe_error(
    exc: BaseException,
    *,
    expected_code: str,
    canary: str,
) -> None:
    assert canary not in str(exc), f"exception text leaked canary: {exc!r}"
    assert all(canary not in repr(arg) for arg in exc.args), (
        f"exception args leaked canary: {exc.args!r}"
    )
    assert isinstance(exc, SafeError)
    assert isinstance(exc, VaultError)
    assert isinstance(exc, InvalidIntakeError)
    assert str(exc) == expected_code
    assert exc.args == (expected_code,)
    assert exc.__cause__ is None
    assert exc.__context__ is None


@pytest.mark.parametrize(
    ("case", "expected_code"),
    [
        ("encode_metadata_value", "invalid_metadata"),
        ("encode_metadata_key", "invalid_metadata"),
        ("seal_document_metadata", "invalid_metadata"),
        ("seal_document_text", "invalid_text"),
        ("source_digest_ref", "invalid_source_ref"),
    ],
)
def test_vault_lone_surrogate_inputs_raise_fixed_safe_errors_without_canary_leak(
    case: str, expected_code: str
):
    cipher = VaultCipher(secrets.token_bytes(32))
    doc_id = "doc_" + "2" * 32
    canary = f"PRIVATE-VAULT-CANARY-{case.upper()}-8841"
    surrogate_canary = f"{canary}\ud800"

    with pytest.raises(Exception) as exc_info:
        if case == "encode_metadata_value":
            docs_vault.encode_metadata({"display_name": surrogate_canary})
        elif case == "encode_metadata_key":
            docs_vault.encode_metadata({surrogate_canary: "value"})
        elif case == "seal_document_metadata":
            cipher.seal_document(
                doc_id=doc_id,
                version=1,
                original=CANARY_ORIGINAL,
                metadata={"tags": [surrogate_canary]},
            )
        elif case == "seal_document_text":
            cipher.seal_document(
                doc_id=doc_id,
                version=1,
                original=CANARY_ORIGINAL,
                metadata={"display_name": "ok"},
                text=surrogate_canary,
            )
        elif case == "source_digest_ref":
            cipher.source_digest("imessage", surrogate_canary)

    _assert_fixed_safe_error(exc_info.value, expected_code=expected_code, canary=canary)


@pytest.mark.parametrize(
    ("case", "expected_code"),
    [
        ("metadata_value", "invalid_metadata"),
        ("metadata_key", "invalid_metadata"),
        ("text", "invalid_text"),
        ("source_ref", "invalid_source_ref"),
    ],
)
def test_store_ingest_invalid_private_inputs_raise_fixed_safe_errors_without_canary_leak(
    case: str, expected_code: str, caplog
):
    store, _ = _make_ready_store(b"ingest-canary-error-seed")
    caplog.set_level(logging.DEBUG)
    canary = f"PRIVATE-INGEST-CANARY-{case.upper()}-5519"
    surrogate_canary = f"{canary}\udc00"

    kwargs: dict[str, object] = {
        "mime": "application/pdf",
        "source_kind": "imessage",
    }
    if case == "metadata_value":
        kwargs["metadata"] = {"display_name": surrogate_canary}
    elif case == "metadata_key":
        kwargs["metadata"] = {surrogate_canary: "value"}
    elif case == "text":
        kwargs["text"] = surrogate_canary
    elif case == "source_ref":
        kwargs["source_ref"] = surrogate_canary

    with pytest.raises(Exception) as exc_info:
        store.ingest(CANARY_ORIGINAL, **kwargs)  # type: ignore[arg-type]

    _assert_fixed_safe_error(exc_info.value, expected_code=expected_code, canary=canary)

    sentinel = UnreadSentinelStream()
    with pytest.raises(InvalidIntakeError) as unread_exc:
        store.ingest(sentinel, **kwargs)  # type: ignore[arg-type]
    _assert_fixed_safe_error(
        unread_exc.value, expected_code=expected_code, canary=canary
    )
    assert sentinel.read_calls == 0

    combined_logs = "\n".join(record.getMessage() for record in caplog.records)
    assert canary not in combined_logs


@pytest.mark.parametrize(
    ("case", "expected_code"),
    [
        ("metadata", "invalid_metadata"),
        ("text", "invalid_text"),
        ("state", "invalid_state"),
        ("review_state", "invalid_review_state"),
    ],
)
def test_store_update_content_invalid_private_inputs_raise_fixed_safe_errors_without_canary_leak(
    case: str, expected_code: str, caplog
):
    store, _ = _make_ready_store(b"update-canary-error-seed")
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata=CANARY_METADATA,
        text=CANARY_TEXT,
    )
    caplog.clear()
    caplog.set_level(logging.DEBUG)
    canary = f"PRIVATE-UPDATE-CANARY-{case.upper()}-6623"

    kwargs: dict[str, object] = {"expected_version": 1}
    if case == "metadata":
        kwargs["metadata"] = {"display_name": f"{canary}\ud800"}
    elif case == "text":
        kwargs["text"] = f"{canary}\udfff"
    elif case == "state":
        kwargs["state"] = f"bad-state-{canary}"
    elif case == "review_state":
        kwargs["review_state"] = f"bad-review-{canary}"

    with pytest.raises(Exception) as exc_info:
        store.update_content(receipt.id, **kwargs)  # type: ignore[arg-type]

    _assert_fixed_safe_error(exc_info.value, expected_code=expected_code, canary=canary)

    # Failed validation leaves the stored document untouched at version 1.
    summary = store.get_summary(receipt.id)
    assert summary is not None
    assert summary.version == 1
    assert summary.state == "processing"
    assert summary.review_state == "none"

    combined_logs = "\n".join(record.getMessage() for record in caplog.records)
    assert canary not in combined_logs


def test_update_content_preserves_omitted_fields_and_clears_nullable_fields():
    store, _ = _make_ready_store(b"update-partial-seed")
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata=CANARY_METADATA,
        text=CANARY_TEXT,
    )

    # Partial update sets state and last_error_code while preserving metadata/text/review_state.
    v2 = store.update_content(
        receipt.id,
        expected_version=1,
        state="needs_review",
        last_error_code="ocr_failed",
    )
    assert v2.version == 2
    assert v2.state == "needs_review"
    assert v2.review_state == "none"
    assert v2.last_error_code == "ocr_failed"
    doc_v2 = store.open_document(receipt.id)
    assert doc_v2.metadata == CANARY_METADATA
    assert doc_v2.text == CANARY_TEXT

    # Explicit None clears nullable text and last_error_code while preserving metadata/state.
    v3 = store.update_content(
        receipt.id,
        expected_version=2,
        text=None,
        review_state="pending",
        last_error_code=None,
    )
    assert v3.version == 3
    assert v3.state == "needs_review"
    assert v3.review_state == "pending"
    assert v3.last_error_code is None
    doc_v3 = store.open_document(receipt.id)
    assert doc_v3.metadata == CANARY_METADATA
    assert doc_v3.text is None
    assert store.open_text(receipt.id) is None


# ---------------------------------------------------------------------------
# 7. FastAPI /documents/healthz liveness/readiness surface
# ---------------------------------------------------------------------------


def test_healthz_reports_fixed_liveness_and_readiness_without_counts_or_ids():
    # Missing key reports live (200), readiness setup_required.
    missing_key_app = docs_app.create_app(key_adapter=InMemoryKeyAdapter())
    with TestClient(missing_key_app) as client:
        resp = client.get("/documents/healthz")
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.json() == {"status": "ok", "readiness": "setup_required"}
        # Scaffold hello endpoint must not exist.
        assert client.get("/documents/api/hello").status_code == 404

    # Unsupported platform adapter fails closed with key_unavailable.
    unsupported_app = docs_app.create_app(key_adapter=UnsupportedPlatformKeyAdapter())
    with TestClient(unsupported_app) as client:
        resp = client.get("/documents/healthz")
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.json() == {"status": "ok", "readiness": "key_unavailable"}

    # In-memory key adapter transitions setup_required -> ready after ack,
    # and still exposes only {status, readiness} even with documents stored.
    adapter = InMemoryKeyAdapter.from_seed(b"http-health-seed")
    app = docs_app.create_app(key_adapter=adapter)
    with TestClient(app) as client:
        assert client.get("/documents/healthz").json() == {
            "status": "ok",
            "readiness": "setup_required",
        }
        app.state.store.acknowledge_recovery()
        app.state.store.ingest(
            CANARY_ORIGINAL,
            mime="application/pdf",
            source_kind="web",
            metadata=CANARY_METADATA,
        )
        ready_resp = client.get("/documents/healthz")
        assert ready_resp.status_code == 200
        assert ready_resp.headers.get("cache-control") == "no-store"
        assert ready_resp.json() == {"status": "ok", "readiness": "ready"}

        adapter.set_unavailable("keychain_locked")
        app.state.store.reload_key()
        assert client.get("/documents/healthz").json() == {
            "status": "ok",
            "readiness": "key_unavailable",
        }


# ---------------------------------------------------------------------------
# 8. Manifest discovery + scratch backup + restore/decrypt drill with fake key
# ---------------------------------------------------------------------------


def test_manifest_backup_includes_documents_db_and_restored_copy_decrypts(
    tmp_path, monkeypatch
):
    manifests = discover(WORKTREE_ROOT)
    docs_manifest = next((m for m in manifests if m.name == "documents"), None)
    assert docs_manifest is not None
    assert docs_manifest.route == "/documents"
    assert docs_manifest.host == "127.0.0.1"
    assert docs_manifest.public is False

    # Seed the isolated vault database under NM_DATA_DIR/documents/documents.db.
    key_seed = b"scratch-backup-restore-key-seed"
    store, _ = _make_ready_store(key_seed)
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="imessage",
        source_ref=CANARY_SOURCE_REF,
        metadata=CANARY_METADATA,
        text=CANARY_TEXT,
    )

    # Configure a scratch backup destination on a simulated separate device.
    backup_target = tmp_path / "scratch-ssd"
    backup_target.mkdir()
    monkeypatch.setenv("NM_BACKUP_DIR", str(backup_target))

    data_root = data_dir()
    original_stat = Path.stat

    def _separate_device_stat(path: Path, *args, **kwargs):
        st = original_stat(path, *args, **kwargs)
        if path == data_root:
            fields = list(st)
            fields[2] = backup_target.stat().st_dev + 1
            return os.stat_result(fields)
        return st

    monkeypatch.setattr(Path, "stat", _separate_device_stat)

    backup_set = backup.create_backup(manifests)
    snapshot = backup_set / "documents.db"
    assert snapshot.is_file()

    # Backup snapshot is standalone, passes SQLite integrity_check, and contains no plaintext.
    with closing(sqlite3.connect(snapshot)) as snap_conn:
        assert snap_conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert snap_conn.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    _assert_no_canaries(snapshot.read_bytes())

    # Copy snapshot to an isolated restore location and decrypt with the fake key.
    restore_dir = tmp_path / "restored-host" / "documents"
    restore_dir.mkdir(parents=True)
    restored_db = restore_dir / "documents.db"
    shutil.copy2(snapshot, restored_db)

    restored_store = DocumentStore(
        key_adapter=InMemoryKeyAdapter.from_seed(key_seed),
        db_path=restored_db,
    )
    restored_store.initialize()
    assert restored_store.health() == {"status": "ok", "readiness": "ready"}
    assert restored_store.verify_self_test() is True

    restored_doc = restored_store.open_document(receipt.id)
    assert restored_doc.summary.id == receipt.id
    assert restored_doc.summary.version == 1
    assert restored_doc.summary.state == "processing"
    assert restored_doc.original == CANARY_ORIGINAL
    assert restored_doc.metadata == CANARY_METADATA
    assert restored_doc.text == CANARY_TEXT

    restored_job = restored_store.get_job(receipt.id)
    assert restored_job is not None
    assert restored_job.document_id == receipt.id
    assert restored_job.state == "pending"

    # Restored backup MUST fail closed under a wrong fake key.
    wrong_store = DocumentStore(
        key_adapter=InMemoryKeyAdapter.from_seed(b"wrong-restore-key"),
        db_path=restored_db,
    )
    wrong_store.initialize()
    assert wrong_store.health() == {"status": "ok", "readiness": "key_unavailable"}
    with pytest.raises(VaultCorruptionError) as wrong_exc:
        wrong_store.open_document(receipt.id)
    assert str(wrong_exc.value) == "vault_corrupted"
    assert SCHEMA_VERSION == "nm-doc-v1"


# ---------------------------------------------------------------------------
# 9. R1 blind-index atomicity in complete_job and trash-aware job claiming
# ---------------------------------------------------------------------------


def test_complete_job_replaces_blind_terms_atomically_and_rolls_back_on_term_failure(
    tmp_path,
):
    db_path = tmp_path / "r1-complete-terms.db"
    store, _ = _make_ready_store(b"r1-store-terms-seed", db_path=db_path)
    receipt = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "Lease Copy", "category": "lease"},
    )
    claim = store.claim_next_job()
    assert claim is not None and claim.document_id == receipt.id

    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            """
            CREATE TRIGGER abort_doc_terms_insert
            BEFORE INSERT ON document_terms
            BEGIN
                SELECT RAISE(ABORT, 'injected document_terms failure');
            END
            """
        )
        conn.commit()

    try:
        with pytest.raises(sqlite3.IntegrityError):
            store.complete_job(
                receipt.id,
                expected_version=claim.document_version,
                expected_attempts=claim.attempts,
                metadata={"display_name": "Lease Copy", "category": "lease"},
                text="residential tenancy clause",
                state="ready",
                review_state="none",
            )
    finally:
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("DROP TRIGGER IF EXISTS abort_doc_terms_insert")
            conn.commit()

    # Entire transaction rolled back: document stays v1/processing, job stays running, 0 terms.
    summary = store.get_summary(receipt.id)
    job = store.get_job(receipt.id)
    assert (
        summary is not None and summary.version == 1 and summary.state == "processing"
    )
    assert job is not None and job.state == "running" and job.attempts == 1
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM document_terms").fetchone() == (0,)

    # Completing cleanly populates blind digests atomically alongside document & job updates.
    finished = store.complete_job(
        receipt.id,
        expected_version=claim.document_version,
        expected_attempts=claim.attempts,
        metadata={"display_name": "Lease Copy", "category": "lease"},
        text="residential tenancy clause",
        state="ready",
        review_state="none",
    )
    assert finished.document.version == 2
    assert finished.job.state == "done"
    assert [i.id for i in store.list_documents({"q": "tenancy clause"}).items] == [
        receipt.id
    ]


def test_claim_next_job_skips_trashed_documents_until_restored(tmp_path):
    db_path = tmp_path / "r1-trash-claim.db"
    store, _ = _make_ready_store(b"r1-trash-claim-seed", db_path=db_path)

    first = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "Trashed Pending"},
    )
    second = store.ingest(
        CANARY_ORIGINAL,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "Active Pending"},
    )

    trashed = store.trash_document(first.id, expected_version=first.version)
    assert trashed.deleted_at is not None

    # claim_next_job skips trashed `first` and claims active `second` instead.
    claim = store.claim_next_job()
    assert claim is not None and claim.document_id == second.id
    store.complete_job(
        second.id,
        expected_version=claim.document_version,
        expected_attempts=claim.attempts,
        metadata={"display_name": "Active Pending", "category": "other"},
        text="active body",
        state="ready",
        review_state="none",
    )
    # While `first` remains trashed, no job is claimable.
    assert store.claim_next_job() is None

    # Restoring `first` makes its pending job claimable again at the restored version.
    restored = store.restore_document(first.id, expected_version=trashed.version)
    restored_claim = store.claim_next_job()
    assert restored_claim is not None
    assert restored_claim.document_id == first.id
    assert restored_claim.document_version == restored.version
