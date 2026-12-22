import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from nm_core import backup
from nm_core.db import connect
from nm_core.manifest import discover


@pytest.fixture
def roots(tmp_path, monkeypatch):
    data, target = tmp_path / "data", tmp_path / "ssd"
    data.mkdir()
    target.mkdir()
    monkeypatch.setenv("NM_DATA_DIR", str(data))
    monkeypatch.setenv("NM_BACKUP_DIR", str(target))
    return data, target


@pytest.fixture
def separate_device(roots, monkeypatch):
    data, target = roots
    original = Path.stat

    def stat(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if path == data:
            fields = list(result)
            fields[2] = target.stat().st_dev + 1
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(Path, "stat", stat)


def manifests(tmp_path, *names):
    for port, name in enumerate(names, 8200):
        directory = tmp_path / "services" / name
        directory.mkdir(parents=True)
        (directory / "service.toml").write_text(
            f'name = "{name}"\nroute = "/{name}"\nport = {port}\n'
        )
    return discover(tmp_path)


def test_snapshots_a_live_wal_database(tmp_path, separate_device, monkeypatch):
    services = manifests(tmp_path, "future-service", "no-db-yet")
    progress_calls = 0
    original_connect = sqlite3.connect
    with closing(connect("future-service")) as writer:
        with writer:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("CREATE TABLE events (batch INTEGER, payload BLOB)")
            writer.execute("INSERT INTO events VALUES (1, zeroblob(2000000))")

        class WithConcurrentWrites(sqlite3.Connection):
            def backup(self, dest, **kwargs):
                def progress(status, remaining, total):
                    nonlocal progress_calls
                    if status == sqlite3.SQLITE_OK and not progress_calls:
                        progress_calls += 1
                        with writer:
                            writer.execute("UPDATE events SET batch = 2")
                            writer.execute("INSERT INTO events VALUES (2, X'12')")

                return super().backup(dest, progress=progress, **kwargs)

        def with_writer(path, *args, **kwargs):
            if str(path).endswith("?mode=ro"):
                kwargs["factory"] = WithConcurrentWrites
            return original_connect(path, *args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", with_writer)
        kept = backup.create_backup(services)
        assert progress_calls == 1
        assert list(map(tuple, writer.execute("SELECT batch FROM events"))) == [
            (2,),
            (2,),
        ]
        assert [file.name for file in kept.iterdir()] == ["future-service.db"]
        with closing(original_connect(kept / "future-service.db")) as snapshot:
            assert snapshot.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert snapshot.execute("PRAGMA journal_mode").fetchone() == ("delete",)
            assert snapshot.execute("SELECT batch FROM events").fetchall() == [(1,)]


def test_failed_integrity_check_keeps_no_part_of_set(
    tmp_path, roots, separate_device, monkeypatch
):
    services = manifests(tmp_path, "good", "rejected")
    for service in services:
        with closing(connect(service.name)) as db:
            db.execute("CREATE TABLE data (value INTEGER)")
    original_connect = sqlite3.connect

    class FailedCheck(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql == "PRAGMA integrity_check":
                return Mock(**{"fetchall.return_value": [("index mismatch",)]})
            return super().execute(sql, *args)

    def with_failed_check(path, *args, **kwargs):
        if str(path).endswith("/rejected.db?mode=rw"):
            kwargs["factory"] = FailedCheck
        return original_connect(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", with_failed_check)
    with pytest.raises(ValueError, match="rejected: SQLite integrity_check failed"):
        backup.create_backup(services)
    assert list(roots[1].iterdir()) == []


@pytest.mark.parametrize(
    ("destination", "error"),
    [
        (None, "set NM_BACKUP_DIR"),
        ("relative", "absolute directory"),
        ("missing", "cannot open NM_BACKUP_DIR directory"),
        ("file", "cannot open NM_BACKUP_DIR directory"),
        ("same-device", "same device"),
        ("unwritable", "readable, writable and searchable"),
    ],
)
def test_destination_refused(roots, monkeypatch, caplog, request, destination, error):
    data, target = roots
    if destination is None:
        monkeypatch.delenv("NM_BACKUP_DIR")
    elif destination == "relative":
        monkeypatch.setenv("NM_BACKUP_DIR", "relative")
    elif destination == "missing":
        target.rmdir()
    elif destination == "file":
        target.rmdir()
        target.touch()
    elif destination == "unwritable":
        request.getfixturevalue("separate_device")
        monkeypatch.setattr(os, "access", lambda *args, **kwargs: False)
    with pytest.raises(ValueError, match=error):
        backup.create_backup([])
    assert len(caplog.records) == 1
    assert caplog.messages[0].startswith("backup failed: ")
    assert error in caplog.messages[0]
    with pytest.raises(ValueError, match=error):
        backup.latest_backup(data, os.getenv("NM_BACKUP_DIR"))
    if destination == "missing":
        assert not target.exists()
    elif target.is_dir():
        assert list(target.iterdir()) == []


def test_retention_only_prunes_complete_sets(tmp_path, roots, separate_device):
    data, target = roots
    services = manifests(tmp_path, "new-service")
    with closing(connect("new-service")) as db:
        db.execute("CREATE TABLE data (value INTEGER)")
    partial = target / ".pending-leftover"
    partial.mkdir()
    malformed = target / "nm-backup-20261301T000000.000000Z"
    malformed.mkdir()
    with pytest.raises(ValueError, match="no complete backup sets yet"):
        backup.latest_backup(data, str(target))

    published = [backup.create_backup(services) for _ in range(31)]
    assert set(target.iterdir()) == {*published[1:], partial, malformed}


def _seed_documents_backup_fixture(db_path: Path) -> tuple[str, tuple[str, ...]]:
    from nm_svc_documents import (
        InMemoryKeyAdapter,
        acknowledge_vault_recovery,
        init_vault_key,
        parse_recovery_key,
    )
    from nm_svc_documents.store import DocumentStore

    adapter = InMemoryKeyAdapter()
    delivered: list[str] = []
    init_vault_key(delivered.append, key_adapter=adapter, db_path=db_path)
    recovery = delivered[0]
    acknowledge_vault_recovery(key_adapter=adapter, db_path=db_path)

    store = DocumentStore(key_adapter=adapter, db_path=db_path)
    store.initialize()

    active_bytes = b"%PDF-1.4\n% BACKUP-ACTIVE-PDF-CANARY-7711\n%%EOF\n"
    active = store.ingest(
        active_bytes,
        mime="application/pdf",
        source_kind="web",
        metadata={
            "display_name": "Initial Active",
            "original_filename": "raw-pass.pdf",
        },
    )
    claim_active = store.claim_next_job()
    assert claim_active is not None and claim_active.document_id == active.id
    active_done = store.complete_job(
        active.id,
        expected_version=claim_active.document_version,
        expected_attempts=claim_active.attempts,
        metadata={
            "display_name": "BACKUP-PASSPORT-TITLE-7711",
            "original_filename": "BACKUP-ORIG-FILENAME-7711.pdf",
            "category": "passport",
            "tags": ["backup-tag-canary-7711"],
            "issue_date": "2021-03-10",
            "expiry_date": "2026-03-10",
            "confirmations": {"category": True, "expiry_date": True},
        },
        text="synthetic passport ocrphrase7711 expiration clause",
        state="ready",
        review_state="none",
    )
    store.record_reminder_receipts(
        active.id,
        document_version=active_done.document.version,
        emitted_threshold="30d",
        event_external_id=f"expiry:{active.id}:{active_done.document.version}:30d",
        emitted_at="2026-02-18T12:00:00.000000Z",
        skipped_thresholds=("180d", "90d"),
    )

    trashed_bytes = b"\xff\xd8\xff\xe0BACKUP-TRASHED-JPG-CANARY-7712\xff\xd9"
    trashed = store.ingest(
        trashed_bytes,
        mime="image/jpeg",
        source_kind="web",
        metadata={"display_name": "BACKUP-TRASHED-TITLE-7712"},
    )
    claim_trashed = store.claim_next_job()
    assert claim_trashed is not None and claim_trashed.document_id == trashed.id
    trashed_done = store.complete_job(
        trashed.id,
        expected_version=claim_trashed.document_version,
        expected_attempts=claim_trashed.attempts,
        metadata={"display_name": "BACKUP-TRASHED-TITLE-7712", "category": "warranty"},
        text="synthetic trashed ocrtrashed7712 coverage",
        state="ready",
        review_state="none",
    )
    store.trash_document(trashed.id, expected_version=trashed_done.document.version)

    tax_ok_bytes = b"%PDF-1.4\n% BACKUP-TAX-INCLUDED-CANARY-7714\n%%EOF\n"
    tax_ok = store.ingest(
        tax_ok_bytes,
        mime="application/pdf",
        source_kind="web",
        metadata={"display_name": "BACKUP-TAX-TITLE-7714"},
    )
    claim_tax = store.claim_next_job()
    assert claim_tax is not None and claim_tax.document_id == tax_ok.id
    store.complete_job(
        tax_ok.id,
        expected_version=claim_tax.document_version,
        expected_attempts=claim_tax.attempts,
        metadata={
            "display_name": "BACKUP-TAX-TITLE-7714",
            "category": "tax_receipt",
            "tax_year": 2025,
            "confirmations": {"category": True, "tax_year": True},
        },
        text="synthetic tax slip ocrtax7714",
        state="ready",
        review_state="none",
    )
    store.record_tax_reminder_receipt(
        2025,
        event_external_id="tax:2025",
        emitted_at="2026-02-01T08:00:00.000000Z",
    )

    pending_bytes = b"%PDF-1.4\n% BACKUP-PENDING-PDF-CANARY-7713\n%%EOF\n"
    store.ingest(
        pending_bytes,
        mime="application/pdf",
        source_kind="imessage",
        source_ref="BACKUP-IMESSAGE-REF-CANARY-7713",
        metadata={"display_name": "BACKUP-PENDING-TITLE-7713"},
    )

    canaries = (
        recovery,
        parse_recovery_key(recovery).hex(),
        "BACKUP-ACTIVE-PDF-CANARY-7711",
        "BACKUP-PASSPORT-TITLE-7711",
        "BACKUP-ORIG-FILENAME-7711",
        "backup-tag-canary-7711",
        "ocrphrase7711",
        "2021-03-10",
        "2026-03-10",
        "BACKUP-TRASHED-JPG-CANARY-7712",
        "BACKUP-TRASHED-TITLE-7712",
        "ocrtrashed7712",
        "BACKUP-PENDING-PDF-CANARY-7713",
        "BACKUP-IMESSAGE-REF-CANARY-7713",
        "BACKUP-PENDING-TITLE-7713",
        "BACKUP-TAX-INCLUDED-CANARY-7714",
        "BACKUP-TAX-TITLE-7714",
        "ocrtax7714",
    )
    return recovery, canaries


def test_documents_backup_snapshot_integrity_tables_and_no_plaintext_canary(
    roots, separate_device
):
    data, target = roots
    repo_root = Path(__file__).resolve().parents[1]
    docs_manifest = next(m for m in discover(repo_root) if m.name == "documents")
    db_path = data / "documents" / "documents.db"

    _, canaries = _seed_documents_backup_fixture(db_path)

    published = backup.create_backup([docs_manifest])
    snapshot = published / "documents.db"
    assert snapshot.is_file()
    assert (snapshot.stat().st_mode & 0o777) == 0o600
    assert backup.latest_backup(data, str(target)) is not None

    with closing(sqlite3.connect(snapshot)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        ack = conn.execute(
            "SELECT recovery_acknowledged_at FROM vault_state WHERE singleton = 1"
        ).fetchone()
        assert ack is not None and ack[0] is not None
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone() == (4,)
        term_rows = conn.execute("SELECT term_digest FROM document_terms").fetchall()
        assert len(term_rows) > 0
        assert all(isinstance(row[0], bytes) and len(row[0]) == 32 for row in term_rows)
        job_states = {
            row[0] for row in conn.execute("SELECT state FROM document_jobs").fetchall()
        }
        assert {"pending", "done"} <= job_states
        receipts = conn.execute(
            "SELECT threshold, status, event_external_id, emitted_at "
            "FROM reminder_receipts ORDER BY threshold"
        ).fetchall()
        assert len(receipts) == 3
        by_threshold = {row[0]: row[1:] for row in receipts}
        assert by_threshold["30d"][0] == "emitted"
        assert by_threshold["30d"][1] is not None and by_threshold["30d"][2] is not None
        assert by_threshold["180d"] == ("skipped", None, None)
        assert by_threshold["90d"] == ("skipped", None, None)
        assert conn.execute(
            "SELECT tax_year, event_external_id FROM tax_reminder_receipts"
        ).fetchall() == [(2025, "tax:2025")]

    raw_bytes = snapshot.read_bytes()
    for canary in canaries:
        assert canary.encode("utf-8") not in raw_bytes
        assert canary.lower().encode("utf-8") not in raw_bytes


def test_backup_is_stale_reuses_complete_set_policy(roots, separate_device):
    data, target = roots
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    max_age = timedelta(hours=24)

    # Empty destination (or only incomplete/malformed dirs) is stale via NoCompleteBackupError.
    (target / ".pending-leftover").mkdir()
    (target / "nm-backup-20261301T000000.000000Z").mkdir()
    with pytest.raises(backup.NoCompleteBackupError, match="no complete backup sets"):
        backup.latest_backup(data, str(target))
    assert backup.backup_is_stale(data, str(target), max_age, now=now) is True

    # Strictly older than 24h is stale.
    stale = now - timedelta(hours=24, seconds=1)
    (target / f"nm-backup-{stale.strftime('%Y%m%dT%H%M%S.%fZ')}").mkdir()
    assert backup.backup_is_stale(data, str(target), max_age, now=now) is True

    # Exactly 24h old is not older than 24h.
    exact = now - timedelta(hours=24)
    (target / f"nm-backup-{exact.strftime('%Y%m%dT%H%M%S.%fZ')}").mkdir()
    assert backup.backup_is_stale(data, str(target), max_age, now=now) is False

    # Future timestamp is not treated as stale.
    future = now + timedelta(hours=1)
    (target / f"nm-backup-{future.strftime('%Y%m%dT%H%M%S.%fZ')}").mkdir()
    assert backup.backup_is_stale(data, str(target), max_age, now=now) is False


def test_backup_is_stale_propagates_destination_errors(roots):
    data, target = roots
    # Same device (without separate_device) propagates ValueError rather than True.
    with pytest.raises(ValueError, match="same device"):
        backup.backup_is_stale(data, str(target), timedelta(hours=24))
    with pytest.raises(ValueError, match="set NM_BACKUP_DIR"):
        backup.backup_is_stale(data, None, timedelta(hours=24))
