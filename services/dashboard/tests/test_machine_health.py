import json
import os
import sqlite3
import threading
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from nm_core import backup, db
from nm_core.manifest import discover
from nm_core.web import REPO_ROOT
from nm_svc_dashboard import machine_health as health
from nm_svc_dashboard.app import app

NOW = datetime(2030, 1, 1, 12, tzinfo=UTC)
ID = "a" * 32
GIB = 1 << 30
MACHINES = "/api/machines"
REPORTS = f"{MACHINES}/reports"


def report(observed=NOW, **fields):
    return dict(
        {
            "version": 1,
            "machine_id": ID,
            "name": "test-laptop",
            "observed_at": observed.isoformat(),
            "path_detail": "aggregate",
            "system": {"os": "macOS", "os_version": "26.1", "uptime_seconds": 0},
            "disk": {"path": "/", "total_bytes": 200 * GIB, "free_bytes": 25 * GIB},
            "battery": None,
            "scratch": {"path": "~/.zeta/scratch", "bytes": 1, "largest": []},
            "worktrees": {
                "path": "$ZETA_REPOS/.worktrees",
                "bytes": 0,
                "count": 0,
                "largest": [],
            },
            "sync": {
                "started_at": (observed - timedelta(minutes=10)).isoformat(),
                "finished_at": observed.isoformat(),
                "ok": True,
                "error_code": None,
                "failed_count": 0,
                "uploaded_bytes": 0,
                "freed_bytes": 0,
                "worktrees_removed": 0,
                "worktrees_freed_bytes": 0,
            },
        },
        **fields,
    )


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NM_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.delenv("NM_BACKUP_DIR", raising=False)
    return tmp_path


@pytest.fixture
def store(isolated_db):
    health.initialize()


@pytest.fixture
def client(isolated_db):
    with TestClient(app) as http:
        yield http
    for thread in threading.enumerate():
        if thread.name == "dashboard-startup-backup":
            thread.join(timeout=5)


def expect(response, status, body):
    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == body


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("extra", "unrecognized"),
        ("version", True),
        ("version", 1.0),
        ("machine_id", "A" * 32),
        ("name", "a" * 101),
        ("name", "test\x00laptop"),
        ("name", "./test"),
        ("path_detail", "full"),
        ("system.extra", "unrecognized"),
        ("system.uptime_seconds", 10 * 365 * 86400 + 1),
        ("system.os_version", "26.1 extra"),
        ("disk.total_bytes", 1 << 63),
        ("disk.total_bytes", 0),
        ("disk.free_bytes", True),
        ("disk.free_bytes", 1.0),
        ("disk.free_bytes", -1),
        ("disk.free_bytes", 201 * GIB),
        ("disk.path", "/Volumes/test"),
        (
            "battery",
            {"maximum_capacity_percent": 101, "cycle_count": 1, "condition": "normal"},
        ),
        ("sync.ok", 1),
        ("sync.error_code", "raw stderr"),
        ("sync.finished_at", "2000-01-01T12:00:00Z"),
        ("observed_at", "2030-01-01T12:00:00"),
        ("observed_at", "2030-01-01T12:00:00+00:60"),
        ("collection_errors", ["unknown"]),
        ("scratch.largest", [{"path": "~/.zeta/scratch/example", "bytes": 1}]),
        ("worktrees.largest", [{"path": "$REPO/.worktrees/example", "bytes": 1}]),
    ],
)
def test_reject_invalid_fields(store, field, value):
    payload = report()
    parent, _, leaf = field.rpartition(".")
    (payload[parent] if parent else payload)[leaf] = value
    with pytest.raises(health.InvalidReport):
        health.record(payload, NOW)
    assert health.list_machines(NOW) == []


def test_paths(store):
    payload = report(path_detail="named")
    for section, good, bad in (
        ("scratch", "~/.zeta/scratch/lanes/example", "/private/example"),
        ("worktrees", "$REPO/.worktrees/example", "$REPO/.worktrees/../example"),
    ):
        prefix = good.rsplit("/", 1)[0]
        for path in (
            bad,
            prefix + "/one/two",
            prefix + "/%2e%2e",
            prefix + "/" + "x" * 101,
        ):
            payload[section]["largest"] = [{"path": path, "bytes": 1}]
            with pytest.raises(health.InvalidReport):
                health.record(payload, NOW)
        row = {"path": good, "bytes": 1}
        payload[section]["largest"] = [row] * 6
        with pytest.raises(health.InvalidReport):
            health.record(payload, NOW)
        payload[section]["largest"] = [row]
    assert health.record(payload, NOW)
    assert health.list_machines(NOW)[0]["latest"]["scratch"] == payload["scratch"]


def test_http_body_version_guard_and_legacy_endpoints(client, monkeypatch):
    expect(client.get(MACHINES), 200, {"machines": []})
    expect(client.post(REPORTS, content=b"{"), 400, {"detail": "invalid_report"})
    expect(
        client.post(REPORTS, content=b'{"version":0,"version":1}'),
        400,
        {"detail": "invalid_report"},
    )
    expect(
        client.post(REPORTS, json={"version": 2}),
        422,
        {"detail": "unsupported_version"},
    )
    expect(
        client.post(REPORTS, content=b"x" * 32769), 413, {"detail": "report_too_large"}
    )
    expect(
        client.post(REPORTS, content=iter([b"x" * 16384, b"x" * 16385])),
        413,
        {"detail": "report_too_large"},
    )
    expect(
        client.post(REPORTS, headers={"origin": "https://other.example"}, json={}),
        403,
        {"detail": "Cross-origin mutation denied"},
    )
    assert client.get("/healthz").json() == {"status": "ok"}
    monkeypatch.setattr("nm_svc_dashboard.app.discover", lambda _: [])
    services = client.get("/api/services")
    assert services.status_code == 200
    assert set(services.json()) == {
        "checked_at",
        "error",
        "services",
        "storage",
        "revision",
    }
    assert "cache-control" not in services.headers


def test_http_lifecycle(client):
    now = datetime.now(UTC)
    original = report(now)
    content = json.dumps(original).encode().ljust(32768)
    expect(client.post(REPORTS, content=content), 201, {"ok": True})
    initial = client.get(MACHINES).json()["machines"][0]
    duplicate = report(now.astimezone(timezone(timedelta(hours=1))), name="other-name")
    expect(client.post(REPORTS, json=duplicate), 200, {"ok": True})
    expect(client.get(MACHINES), 200, {"machines": [initial]})
    patch = f"{MACHINES}/{ID}"
    expect(
        client.patch(patch, json={"retired": True, "other": False}),
        400,
        {"detail": "invalid_patch"},
    )
    expect(client.patch(patch, json={"retired": 1}), 400, {"detail": "invalid_patch"})
    expect(
        client.patch(f"{MACHINES}/{'b' * 32}", json={"retired": True}),
        404,
        {"detail": "machine_not_found"},
    )
    expect(client.patch(patch, json={"retired": True}), 200, {"ok": True})
    expect(client.get(MACHINES), 200, {"machines": []})
    expect(client.post(REPORTS, json=original), 409, {"detail": "machine_retired"})
    retired = client.get(f"{MACHINES}?include_retired=1").json()["machines"][0]
    assert retired["history"] == initial["history"]
    assert (retired["state"], retired["warnings"]) == ("retired", [])
    expect(client.patch(patch, json={"retired": False}), 200, {"ok": True})
    expect(client.post(REPORTS, json=original), 200, {"ok": True})
    expect(
        client.post(REPORTS, json=report(now, machine_id="b" * 32)), 201, {"ok": True}
    )
    cards = client.get(MACHINES).json()["machines"]
    assert [card["id"] for card in cards] == ["b" * 32, ID]
    assert [card["name"] for card in cards] == [original["name"]] * 2


def test_time_window_and_receive_time_staleness(store):
    for days in (-1, 1):
        edge = timedelta(days=days)
        with pytest.raises(health.InvalidReport):
            health.record(report(NOW + edge + timedelta(seconds=days)), NOW)
        assert health.record(report(NOW + edge), NOW)
    for delay, state in (
        (timedelta(hours=36), "healthy"),
        (timedelta(hours=36, seconds=1), "stale"),
    ):
        [card] = health.list_machines(NOW + delay)
        assert card["state"] == state
        assert card["latest"] is not None
        assert card["last_report_at"] == NOW.isoformat(timespec="microseconds")


@pytest.mark.parametrize(
    ("total", "free", "state", "disk_warnings"),
    [
        (500, 50 * GIB, "warning", []),
        (500, 50 * GIB - 1, "warning", ["low disk"]),
        (500, 25 * GIB, "warning", ["low disk"]),
        (500, 25 * GIB - 1, "critical", ["critical disk"]),
        (100, 25 * GIB, "warning", []),
        (100, 25 * GIB - 1, "warning", ["low disk"]),
        (100, 10 * GIB, "warning", ["low disk"]),
        (100, 10 * GIB - 1, "critical", ["critical disk"]),
    ],
)
def test_warning_thresholds_and_stale_priority(
    store, total, free, state, disk_warnings
):
    payload = report(disk={"path": "/", "total_bytes": total * GIB, "free_bytes": free})
    payload["sync"]["ok"] = False
    health.record(payload, NOW)
    [card] = health.list_machines(NOW)
    assert card["state"] == state
    assert card["warnings"] == [*disk_warnings, "sync failed", "battery unavailable"]
    [old] = health.list_machines(NOW + timedelta(hours=40))
    assert old["state"] == state
    assert old["warnings"] == [*disk_warnings, "sync failed", "stale"]


def test_missing_is_informational(store):
    health.record(
        report(disk=None, sync=None, collection_errors=["disk_unavailable"]), NOW
    )
    [card] = health.list_machines(NOW)
    assert card["state"] == "healthy"
    assert card["warnings"] == [
        "disk unavailable",
        "sync result unavailable",
        "battery unavailable",
    ]
    assert card["history"] == []


def test_daily_history_and_prune_use_different_clocks(store):
    for age in reversed(range(93)):
        received = NOW - timedelta(days=age)
        health.record(report(received - timedelta(hours=20)), received)
    # Latest observation on the same UTC day wins, even if a later report has no disk.
    latest_daily = NOW - timedelta(hours=17)
    health.record(report(latest_daily), NOW)
    health.record(report(latest_daily + timedelta(minutes=1), disk=None), NOW)
    assert health.set_retired(ID, True, NOW)
    [card] = health.list_machines(NOW, include_retired=True)
    trend = [datetime.fromisoformat(point["observed_at"]) for point in card["history"]]
    assert len(trend) == 90
    assert trend == sorted(set(trend))
    assert trend[-1] == latest_daily
    assert trend[0] == NOW - timedelta(days=89, hours=20)
    health.prune(NOW)
    with closing(db.connect("dashboard")) as conn:
        assert conn.execute("SELECT count(*) FROM machine_reports").fetchone()[0] == 93
    health.prune(NOW + timedelta(days=91))
    assert health.set_retired(ID, False, NOW + timedelta(days=91))
    [old] = health.list_machines(NOW + timedelta(days=91))
    assert (old["state"], old["latest"], old["history"]) == ("stale", None, [])


def test_busy_is_retryable_and_does_not_create_a_machine(client, monkeypatch):
    monkeypatch.setattr(db, "BUSY_TIMEOUT", 0.01)
    payload = report(datetime.now(UTC))
    with closing(db.connect("dashboard")) as writer, db.transaction(writer, write=True):
        response = client.post(REPORTS, json=payload)
        assert response.status_code == 503
        assert response.headers["retry-after"] == "1"
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["code"] == "database_busy"
    expect(client.get(MACHINES), 200, {"machines": []})
    expect(client.post(REPORTS, json=payload), 201, {"ok": True})


def test_report_insert_failure_rolls_back_registration(store):
    with closing(db.connect("dashboard")) as conn:
        conn.execute("""
            CREATE TRIGGER reject_report BEFORE INSERT ON machine_reports
            BEGIN SELECT RAISE(ABORT, 'fixture failure'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="fixture failure"):
        health.record(report(), NOW)
    assert health.list_machines(NOW) == []


def test_normal_backup_discovers_dashboard(isolated_db, store, monkeypatch):
    health.record(report(), NOW)
    destination = isolated_db / "backups"
    destination.mkdir()

    @contextmanager
    def local_destination(_data, _configured):
        # Substitute only the device check; keep discovery and snapshotting real.
        fd = os.open(destination, os.O_RDONLY | os.O_DIRECTORY)
        try:
            yield destination, fd
        finally:
            os.close(fd)

    monkeypatch.setattr(backup, "_destination", local_destination)
    snapshot = backup.create_backup(discover(REPO_ROOT)) / "dashboard.db"
    with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True)) as conn:
        assert conn.execute("SELECT id FROM machines").fetchone() == (ID,)
        assert conn.execute(
            "SELECT disk_free_bytes FROM machine_reports"
        ).fetchone() == (25 * GIB,)
