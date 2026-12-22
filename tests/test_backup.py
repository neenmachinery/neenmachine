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
