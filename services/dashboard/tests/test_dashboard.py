import os
import socket
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from nm_core import backup
from nm_core.db import connect
from nm_core.manifest import load_manifest
from nm_svc_dashboard import app as dashboard_app
from nm_svc_dashboard import checks, machine_health
from nm_svc_dashboard.app import app, last_runs, probe, storage


def test_last_runs_never_crashes(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    assert last_runs("missing") == {}, "a missing DB means never run"

    with closing(connect("empty")):
        pass
    assert last_runs("empty") == {}, "a missing schedule_runs table means never run"

    # A live WAL writer, as the service scheduler keeps it open.
    with closing(connect("live")) as writer:
        writer.execute(
            "CREATE TABLE schedule_runs (name TEXT PRIMARY KEY, last_run_at TEXT, status TEXT)"
        )
        with writer:
            writer.execute(
                "INSERT INTO schedule_runs VALUES ('morning', '2026-11-30T08:00:00+00:00', 'ok')"
            )
        assert last_runs("live") == {"morning": ("2026-11-30T08:00:00+00:00", "ok")}

    (tmp_path / "locked").mkdir()
    with closing(sqlite3.connect(tmp_path / "locked" / "locked.db")) as holder:
        holder.execute("CREATE TABLE schedule_runs (name, last_run_at, status)")
        holder.execute("BEGIN EXCLUSIVE")
        assert last_runs("locked") is None, "a locked DB is unreadable, not an error"


def test_probe_reports_down_on_timeout_and_refusal():
    with socket.create_server(("127.0.0.1", 0)) as server:
        # The kernel completes the handshake from the backlog; nothing ever replies.
        port = server.getsockname()[1]
        result = probe(port, "/healthz", timeout=0.2)
    assert result == {"state": "down", "latency_ms": None, "detail": "timed out"}
    assert probe(port, "/healthz", timeout=0.2)["state"] == "down"


def test_storage_reports_bytes_without_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("NM_ARTIFACTS_DIR", raising=False)
    result = storage()
    assert result["data"] and result["artifacts"] is None and result["shared"] is None
    assert not (tmp_path / "artifacts").exists(), "never create the artifacts root"

    (tmp_path / "artifacts" / "blobs").mkdir(parents=True)
    result = storage()
    assert result["shared"] is True
    assert 0 <= result["data"]["free"] <= result["data"]["total"]
    assert str(tmp_path) not in str(result)

    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path / "missing"))
    assert storage() == {"data": None, "artifacts": None, "shared": None}


@pytest.fixture
def isolated_backup_env(tmp_path, monkeypatch):
    data = tmp_path / "data"
    logs = tmp_path / "logs"
    ssd = tmp_path / "ssd"
    ssd.mkdir()
    monkeypatch.setenv("NM_DATA_DIR", str(data))
    monkeypatch.setenv("NM_LOG_DIR", str(logs))
    monkeypatch.setenv("NM_BACKUP_DIR", str(ssd))

    original_stat = Path.stat

    def fake_stat(path, *args, **kwargs):
        result = original_stat(path, *args, **kwargs)
        if path == data:
            fields = list(result)
            fields[2] = original_stat(ssd).st_dev + 1
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(Path, "stat", fake_stat)
    return data, logs, ssd


def _make_complete_set(ssd: Path, completed_at: datetime) -> Path:
    path = (
        ssd / f"nm-backup-{completed_at.astimezone(UTC).strftime('%Y%m%dT%H%M%S.%fZ')}"
    )
    path.mkdir()
    return path


def test_startup_runs_one_catch_up_backup_when_newest_set_is_stale(
    isolated_backup_env, monkeypatch
):
    _, _, ssd = isolated_backup_env
    _make_complete_set(ssd, datetime.now(UTC) - timedelta(hours=25))

    calls = []
    # Leave the backup directory stale to also prove startup never retries/loops.
    monkeypatch.setattr(
        dashboard_app,
        "create_backup",
        lambda manifests: calls.append(list(manifests)) or ssd / "synthetic",
    )

    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/api/checks").status_code == 200
        assert client.get("/healthz").status_code == 200

    assert len(calls) == 1
    assert any(m.name == "dashboard" for m in calls[0])


def test_startup_runs_one_catch_up_backup_when_no_complete_set_exists(
    isolated_backup_env, monkeypatch
):
    data, _, ssd = isolated_backup_env
    # Incomplete/malformed entries do not count as complete sets.
    (ssd / ".pending-leftover").mkdir()
    (ssd / "nm-backup-20261301T000000.000000Z").mkdir()

    dashboard_manifest = load_manifest(
        Path(__file__).resolve().parents[1] / "service.toml"
    )
    monkeypatch.setattr(dashboard_app, "discover", lambda _: [dashboard_manifest])

    calls = []
    real_create = backup.create_backup

    def spy_create(manifests):
        listed = list(manifests)
        calls.append(listed)
        return real_create(listed)

    monkeypatch.setattr(dashboard_app, "create_backup", spy_create)

    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        newest = client.get("/api/checks").json()["backup"]["newest_at"]

    assert len(calls) == 1
    assert newest is not None
    assert backup.latest_backup(data, str(ssd)).isoformat() == newest


def test_startup_skips_catch_up_backup_when_newest_set_is_fresh(
    isolated_backup_env, monkeypatch
):
    _, _, ssd = isolated_backup_env
    _make_complete_set(ssd, datetime.now(UTC) - timedelta(hours=1))

    calls = []
    monkeypatch.setattr(dashboard_app, "create_backup", calls.append)

    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200

    assert calls == []
    assert dashboard_app.STARTUP_BACKUP_MAX_AGE == timedelta(hours=24)


def test_startup_skips_catch_up_backup_when_newest_set_is_in_the_future(
    isolated_backup_env, monkeypatch
):
    _, _, ssd = isolated_backup_env
    _make_complete_set(ssd, datetime.now(UTC) + timedelta(hours=2))

    calls = []
    monkeypatch.setattr(dashboard_app, "create_backup", calls.append)

    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200

    assert calls == []


@pytest.mark.parametrize("mode", ["unset", "missing", "same-device"])
def test_startup_skips_catch_up_when_backup_destination_unavailable(
    tmp_path, monkeypatch, mode
):
    data = tmp_path / "data"
    logs = tmp_path / "logs"
    ssd = tmp_path / "ssd"
    monkeypatch.setenv("NM_DATA_DIR", str(data))
    monkeypatch.setenv("NM_LOG_DIR", str(logs))
    if mode == "unset":
        monkeypatch.delenv("NM_BACKUP_DIR", raising=False)
    elif mode == "missing":
        monkeypatch.setenv("NM_BACKUP_DIR", str(ssd))
    else:
        ssd.mkdir()
        monkeypatch.setenv("NM_BACKUP_DIR", str(ssd))

    calls = []
    monkeypatch.setattr(dashboard_app, "create_backup", calls.append)

    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200

    assert calls == []


@pytest.mark.parametrize(
    ("exc", "expected_log", "forbidden_log"),
    [
        (
            backup.BackupError("synthetic ssd full"),
            "synthetic ssd full",
            None,
        ),
        (
            RuntimeError("synthetic secret /Volumes/private/token"),
            "RuntimeError",
            "synthetic secret",
        ),
    ],
)
def test_startup_catch_up_failure_does_not_retry_or_block_scheduler(
    isolated_backup_env, monkeypatch, exc, expected_log, forbidden_log
):
    _, logs, ssd = isolated_backup_env
    _make_complete_set(ssd, datetime.now(UTC) - timedelta(hours=30))

    events = []
    real_mh_init = machine_health.initialize
    real_checks_init = checks.initialize

    def trace_mh_init():
        events.append("machine_health.initialize")
        real_mh_init()

    def trace_checks_init():
        events.append("checks.initialize")
        real_checks_init()

    def failing_create(_manifests):
        events.append("create_backup")
        raise exc

    @asynccontextmanager
    async def trace_scheduled(manifest):
        events.append(f"scheduled.enter:{manifest.name}")
        try:
            yield
        finally:
            events.append(f"scheduled.exit:{manifest.name}")

    monkeypatch.setattr(machine_health, "initialize", trace_mh_init)
    monkeypatch.setattr(checks, "initialize", trace_checks_init)
    monkeypatch.setattr(dashboard_app, "create_backup", failing_create)
    monkeypatch.setattr(dashboard_app, "scheduled", trace_scheduled)

    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200

    assert events == [
        "machine_health.initialize",
        "checks.initialize",
        "create_backup",
        "scheduled.enter:dashboard",
        "scheduled.exit:dashboard",
    ]
    log_text = (logs / "dashboard.log").read_text(encoding="utf-8")
    assert expected_log in log_text
    if forbidden_log is not None:
        assert forbidden_log not in log_text


def test_startup_preserves_lifespan_order_error_semantics_and_single_scheduler(
    isolated_backup_env, monkeypatch
):
    _, _, ssd = isolated_backup_env
    _make_complete_set(ssd, datetime.now(UTC) - timedelta(hours=30))

    # Existing manifest schedules are unchanged: no second schedule added.
    manifest = load_manifest(Path(__file__).resolve().parents[1] / "service.toml")
    assert [job.name for job in manifest.schedule] == [
        "nightly-backup",
        "prune-machine-reports",
        "doctor",
    ]

    # Failure in checks.initialize aborts before catch-up backup or scheduler.
    calls = []
    monkeypatch.setattr(
        checks, "initialize", lambda: (_ for _ in ()).throw(RuntimeError("init boom"))
    )
    monkeypatch.setattr(dashboard_app, "create_backup", calls.append)

    @asynccontextmanager
    async def fail_if_scheduled(_manifest):
        calls.append("scheduled")
        yield

    monkeypatch.setattr(dashboard_app, "scheduled", fail_if_scheduled)

    with pytest.raises(RuntimeError, match="init boom"), TestClient(app):
        pass

    assert calls == []


def test_startup_still_fails_if_scheduler_fails(isolated_backup_env, monkeypatch):
    _, _, ssd = isolated_backup_env
    _make_complete_set(ssd, datetime.now(UTC) - timedelta(hours=1))

    @asynccontextmanager
    async def broken_scheduler(_manifest):
        raise ValueError("bad scheduler timezone")
        yield

    monkeypatch.setattr(dashboard_app, "scheduled", broken_scheduler)

    with pytest.raises(ValueError, match="bad scheduler timezone"), TestClient(app):
        pass
