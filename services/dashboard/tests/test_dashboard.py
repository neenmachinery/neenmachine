import fcntl
import os
import shutil
import socket
import sqlite3
import threading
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


def _capture_startup_backup_threads(
    monkeypatch, on_start=None
) -> list[threading.Thread]:
    started: list[threading.Thread] = []
    real_thread = dashboard_app.Thread

    class TrackedThread(real_thread):
        def start(self) -> None:
            started.append(self)
            if on_start is not None:
                on_start(self)
            super().start()

    monkeypatch.setattr(dashboard_app, "Thread", TrackedThread)
    return started


def _join_single_startup_thread(threads: list[threading.Thread]) -> threading.Thread:
    assert len(threads) == 1
    thread = threads[0]
    assert thread.daemon is True
    assert thread.name == "dashboard-startup-backup"
    thread.join(timeout=5)
    assert not thread.is_alive(), "startup backup thread did not finish"
    return thread


def test_startup_readiness_does_not_wait_for_held_catch_up_backup(
    isolated_backup_env, monkeypatch
):
    _, _, ssd = isolated_backup_env
    _make_complete_set(ssd, datetime.now(UTC) - timedelta(hours=25))

    worker_started = threading.Event()
    release_worker = threading.Event()
    worker_done = threading.Event()
    ready = threading.Event()
    shutdown_done = threading.Event()
    worker_threads: list[threading.Thread] = []
    health_status: list[int] = []
    errors: list[BaseException] = []

    def held_create(_manifests):
        worker_threads.append(threading.current_thread())
        worker_started.set()
        try:
            release_worker.wait(timeout=10)
        finally:
            worker_done.set()
        return ssd / "synthetic"

    monkeypatch.setattr(dashboard_app, "create_backup", held_create)

    def run_client():
        try:
            with TestClient(app) as client:
                health_status.append(client.get("/healthz").status_code)
                ready.set()
            shutdown_done.set()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
            ready.set()
            shutdown_done.set()

    driver = threading.Thread(target=run_client, daemon=True)
    driver.start()
    try:
        assert worker_started.wait(timeout=2), "catch-up worker did not start"
        assert ready.wait(timeout=2.0), (
            "TestClient startup and /healthz waited for held catch-up backup"
        )
        assert not errors, f"TestClient failed: {errors!r}"
        assert health_status == [200]
        assert shutdown_done.wait(timeout=2.0), (
            "lifespan shutdown waited for held catch-up backup"
        )
        assert not worker_done.is_set()
    finally:
        release_worker.set()
        driver.join(timeout=5)
        worker_done.wait(timeout=5)
        for thread in worker_threads:
            if thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=5)

    assert len(worker_threads) == 1
    assert worker_threads[0].daemon is True
    assert worker_threads[0].name == "dashboard-startup-backup"
    assert not worker_threads[0].is_alive()


def test_startup_runs_one_catch_up_backup_when_newest_set_is_stale(
    isolated_backup_env, monkeypatch
):
    _, _, ssd = isolated_backup_env
    _make_complete_set(ssd, datetime.now(UTC) - timedelta(hours=25))

    threads = _capture_startup_backup_threads(monkeypatch)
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

    _join_single_startup_thread(threads)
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

    threads = _capture_startup_backup_threads(monkeypatch)
    calls = []
    real_create = backup.create_backup

    def spy_create(manifests):
        listed = list(manifests)
        calls.append(listed)
        return real_create(listed)

    monkeypatch.setattr(dashboard_app, "create_backup", spy_create)

    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        _join_single_startup_thread(threads)
        newest = client.get("/api/checks").json()["backup"]["newest_at"]

    assert len(calls) == 1
    assert newest is not None
    assert backup.latest_backup(data, str(ssd)).isoformat() == newest


def test_startup_skips_catch_up_backup_when_newest_set_is_fresh(
    isolated_backup_env, monkeypatch
):
    _, _, ssd = isolated_backup_env
    _make_complete_set(ssd, datetime.now(UTC) - timedelta(hours=1))

    threads = _capture_startup_backup_threads(monkeypatch)
    calls = []
    monkeypatch.setattr(dashboard_app, "create_backup", calls.append)

    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200

    _join_single_startup_thread(threads)
    assert calls == []
    assert dashboard_app.STARTUP_BACKUP_MAX_AGE == timedelta(hours=24)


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

    threads = _capture_startup_backup_threads(monkeypatch)
    calls = []
    monkeypatch.setattr(dashboard_app, "create_backup", calls.append)

    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200

    _join_single_startup_thread(threads)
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
    backup_calls = []
    real_mh_init = machine_health.initialize
    real_checks_init = checks.initialize

    def trace_mh_init():
        events.append("machine_health.initialize")
        real_mh_init()

    def trace_checks_init():
        events.append("checks.initialize")
        real_checks_init()

    def failing_create(_manifests):
        backup_calls.append(True)
        raise exc

    @asynccontextmanager
    async def trace_scheduled(manifest):
        events.append(f"scheduled.enter:{manifest.name}")
        try:
            yield
        finally:
            events.append(f"scheduled.exit:{manifest.name}")

    threads = _capture_startup_backup_threads(
        monkeypatch, on_start=lambda _thread: events.append("catch_up.start")
    )
    monkeypatch.setattr(machine_health, "initialize", trace_mh_init)
    monkeypatch.setattr(checks, "initialize", trace_checks_init)
    monkeypatch.setattr(dashboard_app, "create_backup", failing_create)
    monkeypatch.setattr(dashboard_app, "scheduled", trace_scheduled)

    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200

    _join_single_startup_thread(threads)
    assert events == [
        "machine_health.initialize",
        "checks.initialize",
        "catch_up.start",
        "scheduled.enter:dashboard",
        "scheduled.exit:dashboard",
    ]
    assert len(backup_calls) == 1
    log_text = (logs / "dashboard.log").read_text(encoding="utf-8")
    assert expected_log in log_text
    if forbidden_log is not None:
        assert forbidden_log not in log_text


def test_startup_catch_up_and_scheduled_backup_serialize_via_destination_lock(
    isolated_backup_env, monkeypatch
):
    data, logs, ssd = isolated_backup_env
    dashboard_manifest = load_manifest(
        Path(__file__).resolve().parents[1] / "service.toml"
    )
    monkeypatch.setattr(dashboard_app, "discover", lambda _: [dashboard_manifest])

    # 1. Startup catch-up acquires the real destination flock; an overlapping
    #    scheduled nightly_backup fails fast with "another backup is running".
    lock_acquired = threading.Event()
    release_catch_up = threading.Event()
    real_write_set = backup._write_set

    def held_write_set(*args, **kwargs):
        lock_acquired.set()
        release_catch_up.wait(timeout=10)
        return real_write_set(*args, **kwargs)

    monkeypatch.setattr(backup, "_write_set", held_write_set)
    threads = _capture_startup_backup_threads(monkeypatch)
    try:
        with TestClient(app) as client:
            assert client.get("/healthz").status_code == 200
            assert lock_acquired.wait(timeout=2), "startup backup did not acquire lock"
            with pytest.raises(backup.BackupError, match="another backup is running"):
                dashboard_app.nightly_backup()
    finally:
        release_catch_up.set()
        if threads:
            _join_single_startup_thread(threads)

    assert backup.latest_backup(data, str(ssd)) is not None

    # 2. If the destination flock is already held (e.g. by the scheduler),
    #    startup catch-up logs safely and exits without retrying.
    monkeypatch.setattr(backup, "_write_set", real_write_set)
    for child in list(ssd.iterdir()):
        if child.is_dir():
            shutil.rmtree(child)

    threads2 = _capture_startup_backup_threads(monkeypatch)
    lock_fd = os.open(ssd, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with TestClient(app) as client:
            assert client.get("/healthz").status_code == 200
            _join_single_startup_thread(threads2)
    finally:
        os.close(lock_fd)

    assert "another backup is running" in (logs / "dashboard.log").read_text(
        encoding="utf-8"
    )
