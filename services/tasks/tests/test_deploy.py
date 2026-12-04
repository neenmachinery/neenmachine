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
from nm_svc_tasks import storage

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "tasks_deploy", ROOT / "services/tasks/check/deploy.py"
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
    assert "tk todo 1" in result and "views 0" in result, result
    with pytest.raises(RuntimeError) as failed:
        deploy.probe_tasks(origin, cli, "NM", "NM-99999")
    assert origin not in str(failed.value), failed.value


def test_tk_lists_a_saved_view_on_the_real_tasks_app(origin):
    api = f"{origin}/tasks/api"
    post(f"{api}/projects", {"key": "NM", "name": "Machine"})
    for title, status in [("open", "todo"), ("finished", "done"), ("other", "todo")]:
        post(f"{api}/projects/NM/tickets", {"title": title, "status": status})
    cli = [sys.executable, str(ROOT / "web/public/tasks/cli"), "--server", origin]

    def tk(*args):
        return json.loads(deploy.run(*cli, "--json", *args).stdout)

    tk(
        "view",
        "create",
        "Open NM",
        "--project",
        "nm",
        "--status",
        "todo",
        "--search",
        "op",
    )
    listed = tk("ticket", "list", "--view-name", "open nm")
    direct = tk(
        "ticket", "list", "--project", "NM", "--status", "todo", "--search", "op"
    )
    assert [t["title"] for t in listed["items"]] == ["open"]
    assert listed == direct
    human = deploy.run(*cli, "view", "list").stdout
    assert "/tasks?view=tickets&project=NM&status=todo&q=op" in human, human


OLD = "2026-01-01T00:00:00.000000Z"
FLOOR = f"""
    CREATE TABLE projects (id TEXT PRIMARY KEY, key TEXT, updated_at TEXT, deleted_at TEXT);
    INSERT INTO projects VALUES ('p', 'NM', '{OLD}', NULL);
    CREATE TABLE tickets (id TEXT PRIMARY KEY, title TEXT, updated_at TEXT);
    INSERT INTO tickets VALUES ('a', 'one', '{OLD}');
    CREATE TABLE ticket_labels (ticket_id TEXT, label TEXT);
    INSERT INTO ticket_labels VALUES ('a', 'ux');
    CREATE TABLE events (id INTEGER PRIMARY KEY, project_key TEXT, occurred_at TEXT);
    INSERT INTO events VALUES (1, 'NM', '{OLD}');
    CREATE TABLE task_changes (
        id INTEGER PRIMARY KEY, entity_type TEXT, entity_id TEXT, op TEXT, occurred_at TEXT
    );
    INSERT INTO task_changes VALUES (1, 'ticket', 'a', 'create', '{OLD}');
"""
MIGRATION = """
    CREATE TABLE saved_views (id TEXT PRIMARY KEY, name_key TEXT UNIQUE, updated_at TEXT);
"""
ADDED = {
    ("table", "saved_views"),
    ("index", "sqlite_autoindex_saved_views_1"),
    ("index", "sqlite_autoindex_saved_views_2"),
}


def migrated(tmp_path, extra="", floor=""):
    db = tmp_path / "tasks.db"
    with closing(sqlite3.connect(db)) as c:
        c.executescript(FLOOR + floor)
    pre = deploy.capture(db)
    with closing(sqlite3.connect(db)) as c:
        c.executescript(MIGRATION + extra)
    return db, pre


def test_verify_accepts_exactly_the_added_objects(tmp_path):
    db, pre = migrated(tmp_path)
    assert deploy.verify(pre, deploy.capture(db), datetime.now(UTC), db, ADDED) == {}


def test_verify_rejects_a_missing_object(tmp_path):
    db, pre = migrated(tmp_path)
    expected = ADDED | {("index", "saved_views_name")}
    with pytest.raises(AssertionError, match="added"):
        deploy.verify(pre, deploy.capture(db), datetime.now(UTC), db, expected)


def test_verify_rejects_an_unexpected_object(tmp_path):
    db, pre = migrated(tmp_path, "CREATE INDEX stray ON tickets (title);")
    with pytest.raises(AssertionError, match="stray"):
        deploy.verify(pre, deploy.capture(db), datetime.now(UTC), db, ADDED)


@pytest.mark.parametrize("written", [timedelta(seconds=1), -timedelta(days=1)])
def test_verify_allows_only_row_changes_written_after_stop(tmp_path, written):
    db, pre = migrated(tmp_path)
    stopped = datetime.now(UTC)
    with closing(sqlite3.connect(db)) as c, c:
        stamp = deploy.iso(stopped + written)
        c.execute("UPDATE tickets SET title='two', updated_at=?", (stamp,))
        c.execute(
            "INSERT INTO task_changes VALUES (2, 'ticket', 'a', 'update', ?)", (stamp,)
        )
    if written > timedelta(0):
        diffs = deploy.verify(pre, deploy.capture(db), stopped, db, ADDED)
        assert diffs == {
            "tickets": {"changed": ["1"], "unexplained": []},
            "task_changes": {"changed": ["2"], "unexplained": []},
        }
    else:
        with pytest.raises(AssertionError, match="unexplained row diff"):
            deploy.verify(pre, deploy.capture(db), stopped, db, ADDED)


# The running service's deletes during the window, each written after stop.
DELETES = {
    "ticket edit clears its labels": """
        UPDATE tickets SET updated_at = :stamp;
        DELETE FROM ticket_labels;
    """,
    "ticket delete cascades to its labels": """
        DELETE FROM ticket_labels;
        DELETE FROM tickets;
        INSERT INTO task_changes VALUES (2, 'ticket', 'a', 'delete', :stamp);
    """,
    "project delete removes its events": """
        UPDATE projects SET deleted_at = :stamp;
        DELETE FROM events;
    """,
    "prune drops changes past retention": "DELETE FROM task_changes;",
}


def deleted_during_window(tmp_path, script, written):
    db, pre = migrated(tmp_path)
    stopped = datetime.now(UTC)
    with closing(sqlite3.connect(db)) as c, c:
        stamp = deploy.iso(stopped + written)
        for statement in filter(str.strip, script.split(";")):
            c.execute(statement, {"stamp": stamp})
    return deploy.verify(pre, deploy.capture(db), stopped, db, ADDED)


@pytest.mark.parametrize("script", DELETES.values(), ids=DELETES)
def test_verify_allows_deletes_the_service_made_after_stop(tmp_path, script):
    diffs = deleted_during_window(tmp_path, script, timedelta(seconds=1))
    assert diffs and not any(d["unexplained"] for d in diffs.values()), diffs


@pytest.mark.parametrize("script", list(DELETES.values())[:3], ids=list(DELETES)[:3])
def test_verify_rejects_deletes_written_before_stop(tmp_path, script):
    with pytest.raises(AssertionError, match="unexplained row diff"):
        deleted_during_window(tmp_path, script, -timedelta(seconds=1))


def test_verify_rejects_a_pruned_change_inside_retention(tmp_path):
    recent = deploy.iso(datetime.now(UTC) - timedelta(days=6))
    script = f"UPDATE task_changes SET occurred_at = '{recent}'"
    db, pre = migrated(tmp_path, floor=script)
    with closing(sqlite3.connect(db)) as c, c:
        c.execute("DELETE FROM task_changes")
    with pytest.raises(AssertionError, match="unexplained row diff"):
        deploy.verify(pre, deploy.capture(db), datetime.now(UTC), db, ADDED)


def test_change_retention_matches_the_prune():
    assert deploy.CHANGE_RETENTION == storage.CHANGE_RETENTION


@pytest.mark.parametrize("added", ["saved_views", "table:", "colum:x"])
def test_added_must_be_type_colon_name_before_anything_runs(added, capsys):
    argv = ["--target", "0" * 40, "--rollback", "1" * 40, "--snapshots", "/nonexistent"]
    with pytest.raises(SystemExit) as exit:
        deploy.main([*argv, "--added", added])
    assert exit.value.code == 2 and "expected TYPE:NAME" in capsys.readouterr().err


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
        added=ADDED,
    )

    d.restore(snap, parts, cap)

    assert downed.exists(), "restore skipped bin/nm down"
    assert deploy.capture(db) == cap
