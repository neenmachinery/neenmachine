"""End-to-end scratch backup, recovery-key-only restore drill, and fail-closed tests (NM-268 R9).

SAFETY INVARIANTS:
- Uses only disposable scratch SQLite databases and deterministic in-memory keys.
- Never touches macOS `login.keychain-db`, live `~/.neenmachine/data`, live services,
  or real personal documents.
"""

from __future__ import annotations

import io
import os
import shutil
import sqlite3
import zipfile
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from nm_core import backup
from nm_core.manifest import discover
from nm_svc_documents import (
    DocumentStore,
    InMemoryKeyAdapter,
    KeyLifecycleError,
    VaultCorruptionError,
    VaultNotReadyError,
    acknowledge_vault_recovery,
    encode_recovery_key,
    generate_master_key,
    init_vault_key,
    inspect_vault,
    parse_recovery_key,
    restore_vault_key,
)
from nm_svc_documents.app import create_app
from nm_svc_documents.models import purge_confirmation_token
from nm_svc_documents.reminders import ActivityIngestReceipt, scan_reminders
from nm_svc_documents.tax import (
    TAX_INDEX_ENTRY_NAME,
    TaxExportBlockedError,
    build_tax_year_summary,
    plan_tax_export,
)

WORKTREE_ROOT = Path(__file__).resolve().parents[3]

ACTIVE_BYTES = b"%PDF-1.4\n% DRILL-ACTIVE-PASSPORT-BYTES-8801\n%%EOF\n"
TRASHED_BYTES = b"\xff\xd8\xff\xe0DRILL-TRASHED-WARRANTY-BYTES-8802\xff\xd9"
PENDING_BYTES = b"%PDF-1.4\n% DRILL-PENDING-IMESSAGE-BYTES-8803\n%%EOF\n"
FAILED_BYTES = b"%PDF-1.4\n% DRILL-FAILED-OCR-BYTES-8804\n%%EOF\n"
TAX_INCLUDED_BYTES = b"%PDF-1.4\n% DRILL-TAX-INCLUDED-2025-BYTES-8805\n%%EOF\n"
TAX_GAP_BYTES = b"%PDF-1.4\n% DRILL-TAX-UNASSIGNED-BYTES-8806\n%%EOF\n"


class _RecordingActivityClient:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self._next_id = 1

    def ingest(self, event: Mapping[str, Any]) -> ActivityIngestReceipt:
        self.events.append(dict(event))
        event_id = self._next_id
        self._next_id += 1
        return ActivityIngestReceipt(event_id=event_id, created=True)


@dataclass(frozen=True)
class _DrillFixture:
    recovery_key: str
    active_id: str
    active_version: int
    trashed_id: str
    trashed_version: int
    pending_id: str
    failed_id: str
    failed_version: int
    tax_included_id: str
    tax_included_version: int
    tax_gap_id: str
    canaries: tuple[str, ...]


def _init_scratch_vault(db_path: Path) -> tuple[str, DocumentStore]:
    adapter = InMemoryKeyAdapter()
    delivered: list[str] = []
    init_vault_key(delivered.append, key_adapter=adapter, db_path=db_path)
    recovery_key = delivered[0]
    acknowledge_vault_recovery(key_adapter=adapter, db_path=db_path)
    store = DocumentStore(key_adapter=adapter, db_path=db_path)
    store.initialize()
    return recovery_key, store


def _ingest_and_complete(
    store: DocumentStore,
    body: bytes,
    *,
    mime: str,
    metadata: dict[str, Any],
    text: str,
    state: str,
    review_state: str,
) -> tuple[str, int]:
    receipt = store.ingest(
        body,
        mime=mime,
        source_kind="web",
        metadata={"display_name": metadata["display_name"]},
    )
    claim = store.claim_next_job()
    assert claim is not None and claim.document_id == receipt.id
    done = store.complete_job(
        receipt.id,
        expected_version=claim.document_version,
        expected_attempts=claim.attempts,
        metadata=metadata,
        text=text,
        state=state,
        review_state=review_state,
    )
    return receipt.id, done.document.version


def _seed_full_vault_state(db_path: Path) -> _DrillFixture:
    recovery_key, store = _init_scratch_vault(db_path)

    active_id, active_version = _ingest_and_complete(
        store,
        ACTIVE_BYTES,
        mime="application/pdf",
        metadata={
            "display_name": "DRILL-PASSPORT-TITLE-8801",
            "original_filename": "DRILL-PASSPORT-ORIG-8801.pdf",
            "category": "passport",
            "tags": ["drill-travel-canary-8801"],
            "issue_date": "2021-03-10",
            "expiry_date": "2026-03-10",
            "confirmations": {"category": True, "expiry_date": True},
        },
        text="synthetic passport renewal needleterm8801 validity",
        state="ready",
        review_state="none",
    )

    trashed_id, trashed_done_ver = _ingest_and_complete(
        store,
        TRASHED_BYTES,
        mime="image/jpeg",
        metadata={
            "display_name": "DRILL-WARRANTY-TRASH-8802",
            "category": "warranty",
        },
        text="synthetic trashed coverage trashneedle8802",
        state="ready",
        review_state="none",
    )
    trashed_summary = store.trash_document(
        trashed_id, expected_version=trashed_done_ver
    )

    failed_receipt = store.ingest(
        FAILED_BYTES,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "DRILL-FAILED-TITLE-8804"},
    )
    failed_claim = store.claim_next_job()
    assert failed_claim is not None and failed_claim.document_id == failed_receipt.id
    failed_done = store.fail_job(
        failed_receipt.id,
        expected_version=failed_claim.document_version,
        expected_attempts=failed_claim.attempts,
        error_code="password_protected_pdf",
    )

    tax_included_id, tax_included_version = _ingest_and_complete(
        store,
        TAX_INCLUDED_BYTES,
        mime="application/pdf",
        metadata={
            "display_name": "DRILL-TAX-2025-INCLUDED-8805",
            "original_filename": "DRILL-TAX-ORIG-8805.pdf",
            "category": "tax_receipt",
            "tax_year": 2025,
            "confirmations": {"category": True, "tax_year": True},
        },
        text="synthetic tax donation receipt taxneedle8805",
        state="ready",
        review_state="none",
    )

    tax_gap_id, _ = _ingest_and_complete(
        store,
        TAX_GAP_BYTES,
        mime="application/pdf",
        metadata={
            "display_name": "DRILL-TAX-UNASSIGNED-8806",
            "category": "tax_receipt",
            "tax_year": None,
            "confirmations": {"category": True, "tax_year": False},
        },
        text="synthetic unassigned receipt gapneedle8806",
        state="needs_review",
        review_state="pending",
    )

    # Emit initial reminders at 2026-02-18 (20 days before 2026-03-10 expiry -> emits 30d,
    # skips 180d & 90d; emits failed:<id>:<ver>; emits annual tax:2025 after Feb 1).
    activity = _RecordingActivityClient()
    scan_result = scan_reminders(
        store,
        activity_client=activity,
        now=datetime(2026, 2, 18, 12, 0, tzinfo=UTC),
        reference_date=date(2026, 2, 18),
    )
    assert scan_result.emitted_expiry == 1
    assert scan_result.emitted_failed == 1
    assert scan_result.emitted_tax == 1
    assert scan_result.skipped_thresholds == 2

    # Ingest one pending iMessage document last so its job stays `pending` in the backup.
    pending_receipt = store.ingest(
        PENDING_BYTES,
        mime="application/pdf",
        source_kind="imessage",
        source_ref="DRILL-IMESSAGE-REF-8803",
        metadata={"display_name": "DRILL-PENDING-TITLE-8803"},
    )

    canaries = (
        recovery_key,
        parse_recovery_key(recovery_key).hex(),
        "DRILL-ACTIVE-PASSPORT-BYTES-8801",
        "DRILL-PASSPORT-TITLE-8801",
        "DRILL-PASSPORT-ORIG-8801",
        "drill-travel-canary-8801",
        "needleterm8801",
        "2021-03-10",
        "2026-03-10",
        "DRILL-TRASHED-WARRANTY-BYTES-8802",
        "DRILL-WARRANTY-TRASH-8802",
        "trashneedle8802",
        "DRILL-PENDING-IMESSAGE-BYTES-8803",
        "DRILL-IMESSAGE-REF-8803",
        "DRILL-PENDING-TITLE-8803",
        "DRILL-FAILED-OCR-BYTES-8804",
        "DRILL-FAILED-TITLE-8804",
        "DRILL-TAX-INCLUDED-2025-BYTES-8805",
        "DRILL-TAX-2025-INCLUDED-8805",
        "DRILL-TAX-ORIG-8805",
        "taxneedle8805",
        "DRILL-TAX-UNASSIGNED-BYTES-8806",
        "DRILL-TAX-UNASSIGNED-8806",
        "gapneedle8806",
    )
    return _DrillFixture(
        recovery_key=recovery_key,
        active_id=active_id,
        active_version=active_version,
        trashed_id=trashed_id,
        trashed_version=trashed_summary.version,
        pending_id=pending_receipt.id,
        failed_id=failed_receipt.id,
        failed_version=failed_done.document.version,
        tax_included_id=tax_included_id,
        tax_included_version=tax_included_version,
        tax_gap_id=tax_gap_id,
        canaries=canaries,
    )


def _create_scratch_backup_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, _DrillFixture]:
    source_data = tmp_path / "source-data"
    backup_root = tmp_path / "scratch-ssd"
    source_data.mkdir()
    backup_root.mkdir()
    monkeypatch.setenv("NM_DATA_DIR", str(source_data))
    monkeypatch.setenv("NM_BACKUP_DIR", str(backup_root))

    real_stat = Path.stat

    def _separate_device(path: Path, *args, **kwargs):
        st = real_stat(path, *args, **kwargs)
        if path == source_data:
            fields = list(st)
            fields[2] = real_stat(backup_root).st_dev + 1
            return os.stat_result(fields)
        return st

    monkeypatch.setattr(Path, "stat", _separate_device)

    fixture = _seed_full_vault_state(source_data / "documents" / "documents.db")
    docs_manifest = next(m for m in discover(WORKTREE_ROOT) if m.name == "documents")
    published = backup.create_backup([docs_manifest])
    snapshot = published / "documents.db"
    assert snapshot.is_file()
    return snapshot, fixture


def _safe_restore_snapshot_with_quarantine(snapshot: Path, target_dir: Path) -> Path:
    """Follow the documented safe restore order: integrity -> quarantine DB/WAL/SHM/journal -> copy."""
    with closing(
        sqlite3.connect(snapshot.resolve().as_uri() + "?mode=ro", uri=True)
    ) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("delete",)

    target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    restored_db = target_dir / "documents.db"

    # Seed decoy pre-existing DB + sidecar journals to verify move-aside order leaves none behind.
    with closing(sqlite3.connect(restored_db)) as decoy:
        decoy.execute("PRAGMA journal_mode=WAL")
        decoy.execute("CREATE TABLE decoy (x INTEGER)")
        decoy.execute("INSERT INTO decoy VALUES (999)")
        decoy.commit()
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{restored_db}{suffix}")
        if not sidecar.exists():
            sidecar.write_bytes(b"stale-sidecar")

    quarantine = target_dir.parent / "quarantine-old-db"
    quarantine.mkdir(mode=0o700)
    for name in (
        "documents.db",
        "documents.db-wal",
        "documents.db-shm",
        "documents.db-journal",
    ):
        existing = target_dir / name
        if existing.exists():
            shutil.move(str(existing), str(quarantine / name))

    shutil.copy2(snapshot, restored_db)
    os.chmod(restored_db, 0o600)
    assert not Path(f"{restored_db}-wal").exists()
    assert not Path(f"{restored_db}-shm").exists()
    assert not Path(f"{restored_db}-journal").exists()
    return restored_db


def _assert_restored_documents_and_pending_job(
    restored: DocumentStore, fx: _DrillFixture
) -> None:
    active_doc = restored.open_document(fx.active_id)
    assert active_doc.original == ACTIVE_BYTES
    assert active_doc.metadata["display_name"] == "DRILL-PASSPORT-TITLE-8801"
    assert active_doc.metadata["expiry_date"] == "2026-03-10"
    assert "needleterm8801" in (active_doc.text or "")
    hits = restored.list_documents({"q": "needleterm8801 validity"})
    assert [item.id for item in hits.items] == [fx.active_id]
    assert hits.items[0].snippet is not None

    assert restored.list_documents({"q": "trashneedle8802"}).items == ()
    trash_page = restored.list_documents({"trash": True})
    assert [item.id for item in trash_page.items] == [fx.trashed_id]
    restored.restore_document(fx.trashed_id, expected_version=fx.trashed_version)
    assert restored.open_original(fx.trashed_id) == TRASHED_BYTES

    pending_job = restored.get_job(fx.pending_id)
    assert pending_job is not None and pending_job.state == "pending"
    dup = restored.ingest(
        PENDING_BYTES,
        mime="application/pdf",
        source_kind="imessage",
        source_ref="DRILL-IMESSAGE-REF-8803",
    )
    assert dup.created is False and dup.id == fx.pending_id
    claimed = restored.claim_next_job()
    assert claimed is not None and claimed.document_id == fx.pending_id
    assert restored.open_original(fx.pending_id) == PENDING_BYTES


def _assert_restored_reminders_and_next_threshold(
    restored: DocumentStore, fx: _DrillFixture
) -> None:
    receipts = {
        r.threshold: r
        for r in restored.list_reminder_receipts(
            fx.active_id, document_version=fx.active_version
        )
    }
    assert set(receipts) == {"180d", "90d", "30d"}
    assert receipts["30d"].status == "emitted"
    assert receipts["180d"].status == "skipped" and receipts["180d"].emitted_at is None
    assert receipts["90d"].status == "skipped" and receipts["90d"].emitted_at is None
    assert len(restored.list_reminder_receipts(fx.failed_id)) == 1
    tax_receipt = restored.get_tax_reminder_receipt(2025)
    assert tax_receipt is not None and tax_receipt.event_external_id == "tax:2025"

    same_day_activity = _RecordingActivityClient()
    same_day = scan_reminders(
        restored,
        activity_client=same_day_activity,
        now=datetime(2026, 2, 18, 13, 0, tzinfo=UTC),
        reference_date=date(2026, 2, 18),
    )
    assert same_day.emitted_total == 0 and same_day_activity.events == []

    next_threshold_activity = _RecordingActivityClient()
    next_scan = scan_reminders(
        restored,
        activity_client=next_threshold_activity,
        now=datetime(2026, 3, 5, 12, 0, tzinfo=UTC),
        reference_date=date(2026, 3, 5),
    )
    assert next_scan.emitted_expiry == 1
    assert next_scan.emitted_failed == 0
    assert next_scan.emitted_tax == 0
    assert [e["external_id"] for e in next_threshold_activity.events] == [
        f"expiry:{fx.active_id}:{fx.active_version}:7d"
    ]


def _assert_restored_tax_summary_and_export(
    restored: DocumentStore,
    adapter: InMemoryKeyAdapter,
    restored_db: Path,
    fx: _DrillFixture,
) -> None:
    summary = build_tax_year_summary(restored, 2025)
    assert summary.counts.included == 1
    assert summary.counts.needs_review == 0
    assert summary.counts.unassigned == 1
    assert summary.has_review_gaps is True
    with pytest.raises(TaxExportBlockedError):
        plan_tax_export(restored, 2025, acknowledge_review_gaps=False)

    app = create_app(key_adapter=adapter, db_path=restored_db)
    with TestClient(app) as client:
        resp = client.get("/documents/api/tax/2025/export?acknowledge_review_gaps=true")
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"
        with zipfile.ZipFile(io.BytesIO(resp.content), "r") as zf:
            names = set(zf.namelist())
            assert TAX_INDEX_ENTRY_NAME in names
            expected_entry = f"tax_receipt-{fx.tax_included_id}.pdf"
            assert expected_entry in names
            assert zf.read(expected_entry) == TAX_INCLUDED_BYTES
            assert "DRILL-TAX-2025-INCLUDED-8805" in zf.read(
                TAX_INDEX_ENTRY_NAME
            ).decode("utf-8")


def test_recovery_key_only_restore_drill_preserves_active_trashed_pending_reminders_and_tax(
    tmp_path, monkeypatch
):
    snapshot, fx = _create_scratch_backup_snapshot(tmp_path, monkeypatch)

    raw_snapshot = snapshot.read_bytes()
    for canary in fx.canaries:
        assert canary.encode("utf-8") not in raw_snapshot
        assert canary.lower().encode("utf-8") not in raw_snapshot

    restored_db = _safe_restore_snapshot_with_quarantine(
        snapshot, tmp_path / "new-host" / "documents"
    )

    new_host_adapter = InMemoryKeyAdapter()
    before_key = inspect_vault(key_adapter=new_host_adapter, db_path=restored_db)
    assert before_key.state == "key_absent"
    assert before_key.recovery_acknowledged is True
    assert before_key.readiness == "key_unavailable"

    wrong_recovery = encode_recovery_key(generate_master_key())
    with pytest.raises(KeyLifecycleError) as wrong_exc:
        restore_vault_key(
            wrong_recovery, key_adapter=new_host_adapter, db_path=restored_db
        )
    assert wrong_exc.value.code == "self_test_failed"
    assert new_host_adapter.check_presence() == "key_missing"

    after_key = restore_vault_key(
        fx.recovery_key, key_adapter=new_host_adapter, db_path=restored_db
    )
    assert after_key.state == "ready"
    assert after_key.readiness == "ready"
    assert after_key.self_test == "ok"

    restored = DocumentStore(key_adapter=new_host_adapter, db_path=restored_db)
    restored.initialize()
    assert restored.health() == {"status": "ok", "readiness": "ready"}
    assert restored.verify_self_test() is True

    _assert_restored_documents_and_pending_job(restored, fx)
    _assert_restored_reminders_and_next_threshold(restored, fx)
    _assert_restored_tax_summary_and_export(restored, new_host_adapter, restored_db, fx)


def test_restored_vault_wrong_key_fails_closed_across_store_lifecycle_and_http(
    tmp_path, monkeypatch
):
    snapshot, fx = _create_scratch_backup_snapshot(tmp_path, monkeypatch)
    restored_db = _safe_restore_snapshot_with_quarantine(
        snapshot, tmp_path / "wrong-key-host" / "documents"
    )

    wrong_key = generate_master_key()
    wrong_adapter = InMemoryKeyAdapter.from_key(wrong_key)

    diag = inspect_vault(key_adapter=wrong_adapter, db_path=restored_db)
    assert diag.state == "self_test_failed"
    assert diag.readiness == "key_unavailable"
    assert diag.self_test == "failed"

    with pytest.raises(KeyLifecycleError) as ack_exc:
        acknowledge_vault_recovery(key_adapter=wrong_adapter, db_path=restored_db)
    assert ack_exc.value.code == "self_test_failed"

    wrong_store = DocumentStore(key_adapter=wrong_adapter, db_path=restored_db)
    wrong_store.initialize()
    assert wrong_store.health() == {"status": "ok", "readiness": "key_unavailable"}

    for direct_open in (
        wrong_store.verify_self_test,
        lambda: wrong_store.open_document(fx.active_id),
        lambda: wrong_store.open_original(fx.active_id),
        lambda: wrong_store.open_metadata(fx.active_id),
        lambda: wrong_store.open_text(fx.active_id),
    ):
        with pytest.raises(VaultCorruptionError) as exc_info:
            direct_open()
        assert str(exc_info.value) == "vault_corrupted"

    activity = _RecordingActivityClient()
    for ready_gated_op in (
        lambda: wrong_store.list_documents({}),
        lambda: wrong_store.list_documents({"q": "needleterm8801"}),
        lambda: wrong_store.get_document(fx.active_id),
        lambda: wrong_store.get_document_text(fx.active_id),
        lambda: wrong_store.open_original_for_version(
            fx.tax_included_id, expected_version=fx.tax_included_version
        ),
        lambda: wrong_store.correct_document(
            fx.active_id,
            expected_version=fx.active_version,
            correction={"display_name": "Should Not Apply"},
        ),
        lambda: wrong_store.trash_document(
            fx.active_id, expected_version=fx.active_version
        ),
        lambda: wrong_store.restore_document(
            fx.trashed_id, expected_version=fx.trashed_version
        ),
        lambda: wrong_store.purge_document(
            fx.trashed_id,
            expected_version=fx.trashed_version,
            confirmation=purge_confirmation_token(fx.trashed_id),
        ),
        lambda: wrong_store.reprocess_document(
            fx.active_id, expected_version=fx.active_version
        ),
        lambda: wrong_store.ingest(
            b"%PDF-1.4\n%%EOF\n", mime="application/pdf", source_kind="web"
        ),
        lambda: build_tax_year_summary(wrong_store, 2025),
        lambda: scan_reminders(
            wrong_store,
            activity_client=activity,
            now=datetime(2026, 3, 5, 12, 0, tzinfo=UTC),
            reference_date=date(2026, 3, 5),
        ),
    ):
        with pytest.raises(VaultNotReadyError) as exc_info:
            ready_gated_op()
        assert str(exc_info.value) == "key_unavailable"
    assert activity.events == []

    # HTTP surface also fails closed with fixed 503 + no-store and zero plaintext leakage.
    app = create_app(key_adapter=wrong_adapter, db_path=restored_db)
    with TestClient(app) as client:
        hz = client.get("/documents/healthz")
        assert hz.status_code == 200
        assert hz.headers.get("cache-control") == "no-store"
        assert hz.json() == {"status": "ok", "readiness": "key_unavailable"}

        responses = [
            client.get("/documents/api/documents"),
            client.get("/documents/api/documents?q=needleterm8801"),
            client.get(f"/documents/api/documents/{fx.active_id}"),
            client.get(f"/documents/api/documents/{fx.active_id}/text"),
            client.get(f"/documents/api/documents/{fx.active_id}/raw"),
            client.get("/documents/api/tax/2025"),
            client.get("/documents/api/tax/2025/export?acknowledge_review_gaps=true"),
            client.post(
                "/documents/api/documents?source=web",
                content=b"%PDF-1.4\n%%EOF\n",
                headers={"Content-Type": "application/pdf"},
            ),
        ]
        for resp in responses:
            assert resp.status_code == 503
            assert resp.headers.get("cache-control") == "no-store"
            assert resp.json()["code"] == "key_unavailable"
            for canary in (
                *fx.canaries,
                encode_recovery_key(wrong_key),
                wrong_key.hex(),
            ):
                assert canary not in resp.text
