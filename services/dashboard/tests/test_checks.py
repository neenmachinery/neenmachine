import json
import subprocess
from contextlib import closing
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from nm_core.db import connect
from nm_svc_dashboard import checks
from nm_svc_dashboard.app import app


@pytest.fixture
def doctor_run(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    checks.initialize()
    calls = []

    def install(returncode, stdout):
        def run(argv, **kwargs):
            calls.append((argv, kwargs["timeout"]))
            if isinstance(stdout, Exception):
                raise stdout
            return subprocess.CompletedProcess(argv, returncode, stdout, b"")

        monkeypatch.setattr(checks.subprocess, "run", run)
        return calls

    return install


def test_doctor_run_stores_failing_check_names_only(doctor_run):
    calls = doctor_run(1, json.dumps({"failed": ["backup", "Serve status"]}).encode())
    checks.run_doctor()
    argv, timeout = calls[0]
    assert argv[1:] == ["doctor", "--json"] and argv[0].endswith("bin/nm")
    assert timeout == checks.DOCTOR_TIMEOUT
    with closing(connect("dashboard")) as db:
        rows = db.execute("SELECT * FROM doctor_result").fetchall()
    assert len(rows) == 1
    assert (rows[0]["exit_status"], json.loads(rows[0]["failed_checks"])) == (
        1,
        ["backup", "Serve status"],
    )
    result = checks.doctor()
    assert result["failed_checks"] == ["backup", "Serve status"]
    assert datetime.fromisoformat(result["checked_at"]).tzinfo is not None

    doctor_run(0, b'{"failed": []}')
    checks.run_doctor()
    assert checks.doctor()["exit_status"] == 0
    assert checks.doctor()["failed_checks"] == []


@pytest.mark.parametrize(
    ("returncode", "stdout"),
    [
        # Details, paths, or a broken run never reach the store.
        (1, b"backup: newest set /Volumes/ssd (40h old); stale\n"),
        (1, json.dumps({"failed": ["/Volumes/ssd/nm-backup"]}).encode()),
        (1, b'{"failed": []}'),
        (0, b'{"failed": ["backup"]}'),
        (2, b'{"failed": ["backup"]}'),
        (1, subprocess.TimeoutExpired("nm", 1)),
    ],
)
def test_doctor_run_failure_keeps_the_stored_result(doctor_run, returncode, stdout):
    doctor_run(0, b'{"failed": []}')
    checks.run_doctor()
    stored = checks.doctor()
    doctor_run(returncode, stdout)
    with pytest.raises(checks.DoctorRunFailed):
        checks.run_doctor()
    assert checks.doctor() == stored


def test_api_checks_reports_doctor_and_newest_backup(doctor_run, monkeypatch):
    newest = datetime(2026, 12, 1, 3, 30, tzinfo=UTC)
    monkeypatch.setattr(checks, "latest_backup", lambda *_: newest)
    with closing(TestClient(app)) as client:  # Do not start the scheduler.
        assert client.get("/api/checks").json() == {
            "doctor": None,
            "backup": {"newest_at": newest.isoformat()},
        }

        def missing(*_):
            raise ValueError("no complete backup sets yet")

        monkeypatch.setattr(checks, "latest_backup", missing)
        doctor_run(1, b'{"failed": ["backup"]}')
        checks.run_doctor()
        body = client.get("/api/checks").json()
    assert body["backup"] == {"newest_at": None}
    assert body["doctor"]["failed_checks"] == ["backup"]
