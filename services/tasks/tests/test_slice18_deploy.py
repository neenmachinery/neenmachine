import importlib.util
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "slice18_deploy", ROOT / "services/tasks/check/slice18_deploy.py"
)
deploy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(deploy)


@pytest.fixture
def origin(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "NM_DATA_DIR": str(tmp_path / "data"),
        "no_proxy": "*",
    }
    app = ["-m", "uvicorn", "nm_svc_tasks.app:app", "--port", str(port)]
    server = subprocess.Popen(
        [sys.executable, *app, "--host", "127.0.0.1"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(250):
            try:
                with urllib.request.urlopen(f"{url}/tasks/healthz", timeout=0.2):
                    break
            except OSError:
                assert server.poll() is None, "tasks exited before becoming healthy"
                time.sleep(0.02)
        else:
            pytest.fail("tasks never became healthy")
        yield url
    finally:
        server.terminate()
        server.wait(10)


def post(url, body):
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.load(response)


def test_live_probes_read_the_real_tasks_app(origin):
    api = f"{origin}/tasks/api"
    post(f"{api}/projects", {"key": "NM", "name": "Machine"})
    ticket = post(f"{api}/projects/NM/tickets", {"title": "probe", "status": "todo"})
    cli = ROOT / "web/public/tasks/cli"

    result = deploy.probe_tasks(origin, cli, "NM", ticket["key"])

    assert result.startswith("probes PASS on tailnet origin"), result
    assert origin not in result, result
    assert "tk todo 1" in result, result
    with pytest.raises(RuntimeError) as failed:
        deploy.probe_tasks(origin, cli, "NM", "NM-99999")
    assert origin not in str(failed.value), failed.value


FLOOR = """
    CREATE TABLE tickets (id TEXT PRIMARY KEY, title TEXT, updated_at TEXT);
    INSERT INTO tickets VALUES ('a', 'one', '2026-01-01T00:00:00.000000Z');
"""
MIGRATION = """
    CREATE TABLE task_changes (id INTEGER PRIMARY KEY, occurred_at TEXT);
    CREATE INDEX task_changes_occurred ON task_changes (occurred_at);
    CREATE TABLE run_receipts (id INTEGER PRIMARY KEY, finished_at TEXT);
    CREATE INDEX run_receipts_finished ON run_receipts (finished_at);
    CREATE TABLE schedule_runs (name TEXT PRIMARY KEY);
"""


def migrated(tmp_path, extra=""):
    db = tmp_path / "tasks.db"
    with closing(sqlite3.connect(db)) as c:
        c.executescript(FLOOR)
    pre = deploy.capture(db)
    with closing(sqlite3.connect(db)) as c:
        c.executescript(MIGRATION + extra)
    return db, pre


def test_verify_accepts_exactly_the_added_objects(tmp_path):
    db, pre = migrated(tmp_path)
    assert deploy.verify(pre, deploy.capture(db), datetime.now(UTC), db) == {}


def test_verify_rejects_an_unexpected_object(tmp_path):
    db, pre = migrated(tmp_path, "CREATE INDEX stray ON tickets (title);")
    with pytest.raises(AssertionError, match="stray"):
        deploy.verify(pre, deploy.capture(db), datetime.now(UTC), db)


@pytest.mark.parametrize("written", [timedelta(seconds=1), -timedelta(days=1)])
def test_verify_allows_only_row_changes_written_after_stop(tmp_path, written):
    db, pre = migrated(tmp_path)
    stopped = datetime.now(UTC)
    with closing(sqlite3.connect(db)) as c, c:
        stamp = deploy.iso(stopped + written)
        c.execute("UPDATE tickets SET title='two', updated_at=?", (stamp,))
    if written > timedelta(0):
        diffs = deploy.verify(pre, deploy.capture(db), stopped, db)
        assert diffs == {"tickets": {"changed": ["1"], "unexplained": []}}
    else:
        with pytest.raises(AssertionError, match="unexplained row diff"):
            deploy.verify(pre, deploy.capture(db), stopped, db)


def test_restore_always_runs_down_even_with_no_listener(tmp_path, monkeypatch):
    real_run = deploy.run

    def run(*args, **kwargs):  # lsof is macOS-only; report "nothing holds it"
        if args[0] == "/usr/sbin/lsof":
            return subprocess.CompletedProcess(args, 1, "", "")
        return real_run(*args, **kwargs)

    monkeypatch.setattr(deploy, "run", run)
    db, _ = migrated(tmp_path)
    cap = deploy.capture(db)
    (tmp_path / "snaps").mkdir()
    snap, parts = deploy.make_snapshot(db, cap, tmp_path / "snaps", "s", {})
    with closing(sqlite3.connect(db)) as c, c:
        c.execute("DELETE FROM tickets")
    downed = tmp_path / "downed"
    with closing(socket.socket()) as s:  # a free port: nothing listens there
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    d = deploy.Deploy(
        **dict.fromkeys(["target", "rollback", "tasks_origin", "project", "ticket"]),
        repo=tmp_path,
        snapshots=tmp_path / "snaps",
        db=db,
        port=port,
        gateways=[],
        up=[],
        down=[sys.executable, "-c", f"open({str(downed)!r}, 'w')"],
        log_dir=tmp_path,
        local=True,
    )

    d.restore(snap, parts, cap)

    assert downed.exists(), "restore skipped bin/nm down"
    assert deploy.capture(db) == cap
