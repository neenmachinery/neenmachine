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
from nm_core.manifest import Manifest
from nm_core.runs import Runs
from nm_svc_tasks import storage
from nm_svc_tasks.model import ArcCreate, Author, DocCreate, ProjectCreate, TicketCreate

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
    CREATE TABLE projects (
        id TEXT PRIMARY KEY, key TEXT, updated_at TEXT, deleted_at TEXT, trash_batch_id TEXT
    );
    INSERT INTO projects VALUES ('p', 'NM', '{OLD}', NULL, NULL);
    -- A table constraint: ADD COLUMN puts the new column text before it, not at the end.
    CREATE TABLE tickets (
        id TEXT PRIMARY KEY, title TEXT, updated_at TEXT, arc_id TEXT,
        deleted_at TEXT, trash_batch_id TEXT, UNIQUE (id, title)
    );
    INSERT INTO tickets VALUES ('a', 'one', '{OLD}', 'r', NULL, NULL);
    CREATE TABLE comments (id TEXT PRIMARY KEY, ticket_id TEXT, created_at TEXT);
    INSERT INTO comments VALUES ('c', 'a', '{OLD}');
    CREATE TABLE ticket_labels (ticket_id TEXT, label TEXT);
    INSERT INTO ticket_labels VALUES ('a', 'ux');
    CREATE TABLE events (
        id INTEGER PRIMARY KEY, ticket_id TEXT, project_key TEXT, occurred_at TEXT
    );
    INSERT INTO events VALUES (1, 'a', 'NM', '{OLD}');
    CREATE TABLE task_changes (
        id INTEGER PRIMARY KEY, entity_type TEXT, entity_id TEXT, op TEXT, occurred_at TEXT
    );
    INSERT INTO task_changes VALUES (1, 'ticket', 'a', 'create', '{OLD}');
    CREATE TABLE task_trash_batches (
        id TEXT PRIMARY KEY, root_type TEXT, root_id TEXT, deleted_at TEXT
    );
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
    db = tmp_path / "data/tasks/tasks.db"  # where nm_core.runs writes for "tasks"
    db.parent.mkdir(parents=True, exist_ok=True)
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


# The running service's writes during the window that a row stamp cannot explain,
# each with the proof the service writes after stop.
EXPLAINED = {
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
    "arc delete unassigns its tickets": """
        UPDATE tickets SET arc_id = NULL;
        INSERT INTO task_changes VALUES (2, 'ticket', 'a', 'update', :stamp);
    """,
}

# The same writes with the proof missing, for another row, or written before stop:
# (floor, window script, the one table that must stay unexplained).
UNEXPLAINED = {
    "ticket delete without a change row": ("", "DELETE FROM tickets;", "tickets"),
    "ticket delete with another ticket's change row": (
        "",
        """
        DELETE FROM tickets;
        INSERT INTO task_changes VALUES (2, 'ticket', 'b', 'delete', :stamp);
        """,
        "tickets",
    ),
    "ticket delete with a change row from before stop": (
        f"INSERT INTO task_changes VALUES (2, 'ticket', 'a', 'delete', '{OLD}');",
        "DELETE FROM tickets;",
        "tickets",
    ),
    "labels cleared with the ticket untouched": (
        "",
        "DELETE FROM ticket_labels;",
        "ticket_labels",
    ),
    "events removed with the project live": ("", "DELETE FROM events;", "events"),
    "events removed for a project deleted before stop": (
        f"UPDATE projects SET deleted_at = '{OLD}';",
        "DELETE FROM events;",
        "events",
    ),
    "arc cleared with another ticket's change row": (
        "",
        """
        UPDATE tickets SET arc_id = NULL;
        INSERT INTO task_changes VALUES (2, 'ticket', 'b', 'update', :stamp);
        """,
        "tickets",
    ),
    "arc cleared with a change row from before stop": (
        f"INSERT INTO task_changes VALUES (2, 'ticket', 'a', 'update', '{OLD}');",
        "UPDATE tickets SET arc_id = NULL;",
        "tickets",
    ),
}


def written_during_window(tmp_path, script, floor=""):
    db, pre = migrated(tmp_path, floor=floor)
    stopped = datetime.now(UTC)
    with closing(sqlite3.connect(db)) as c, c:
        stamp = deploy.iso(stopped + timedelta(seconds=1))
        for statement in filter(str.strip, script.split(";")):
            c.execute(statement, {"stamp": stamp})
    return deploy.verify(pre, deploy.capture(db), stopped, db, ADDED)


@pytest.mark.parametrize("script", EXPLAINED.values(), ids=EXPLAINED)
def test_verify_allows_writes_the_service_proves_after_stop(tmp_path, script):
    diffs = written_during_window(tmp_path, script)
    assert diffs and not any(d["unexplained"] for d in diffs.values()), diffs


@pytest.mark.parametrize("case", UNEXPLAINED.values(), ids=UNEXPLAINED)
def test_verify_rejects_writes_without_their_proof(tmp_path, capsys, case):
    floor, script, table = case
    with pytest.raises(AssertionError, match="unexplained row diff"):
        written_during_window(tmp_path, script, floor)
    line = next(x for x in capsys.readouterr().out.splitlines() if "row diffs" in x)
    diffs = json.loads(line.split(": ", 1)[1])
    assert [t for t, d in diffs.items() if d["unexplained"]] == [table], diffs


# Ticket a in a trash batch written before stop, as storage writes it.
TRASHED = f"""
    INSERT INTO task_trash_batches VALUES ('b', 'ticket', 'a', '{OLD}');
    UPDATE tickets SET deleted_at = '{OLD}', trash_batch_id = 'b';
    INSERT INTO task_changes VALUES (2, 'ticket', 'a', 'trash', '{OLD}');
"""


def test_storage_trash_restore_and_purge_in_the_window_pass_verify(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path / "data"))
    db = tmp_path / "data/tasks/tasks.db"
    local = Author("local")
    storage.initialize()
    storage.create_project(ProjectCreate(key="NM", name="Machine"), local)
    arc = storage.create_arc("NM", ArcCreate(title="arc"), local)
    storage.create_ticket("NM", TicketCreate(title="one", arc_id=arc["id"]), local)
    storage.add_comment("NM-1", "hi", local)
    storage.create_doc("NM", DocCreate(title="doc"), local)
    trashed = []

    def version(key):
        return storage.get_ticket(key)["version"]

    def window(write):
        pre = deploy.capture(db)
        stopped = datetime.now(UTC)
        write()
        diffs = deploy.verify(pre, deploy.capture(db), stopped, db, frozenset())
        assert diffs and not any(d["unexplained"] for d in diffs.values()), diffs

    window(lambda: trashed.append(storage.trash_ticket("NM-1", version("NM-1"))["id"]))
    window(lambda: storage.restore_trash(trashed.pop()))
    trashed.append(storage.trash_ticket("NM-1", version("NM-1"))["id"])
    window(lambda: storage.purge_trash_batch(trashed.pop()))
    window(
        lambda: trashed.append(
            storage.trash_arc(arc["id"], storage.get_arc(arc["id"])["version"])["id"]
        )
    )
    window(lambda: storage.restore_trash(trashed.pop()))
    trashed.append(
        storage.trash_project("NM", storage.get_project("NM")["version"])["id"]
    )
    window(lambda: storage.purge_trash_batch(trashed.pop()))


# Trash writes with their change row missing: (floor, window script, unexplained tables).
TRASH_UNEXPLAINED = {
    "deleted_at set without a change row": (
        "",
        "UPDATE tickets SET deleted_at = :stamp, trash_batch_id = 'b';",
        ["tickets"],
    ),
    "restored with a change row from before stop": (
        TRASHED.replace("'trash'", "'restore'"),
        "UPDATE tickets SET deleted_at = NULL, trash_batch_id = NULL;",
        ["tickets"],
    ),
    "purged without a change row": (
        TRASHED,
        "DELETE FROM comments; DELETE FROM tickets; DELETE FROM task_trash_batches;",
        ["comments", "task_trash_batches", "tickets"],
    ),
}


@pytest.mark.parametrize("case", TRASH_UNEXPLAINED.values(), ids=TRASH_UNEXPLAINED)
def test_verify_rejects_trash_writes_without_their_change_row(tmp_path, capsys, case):
    floor, script, tables = case
    with pytest.raises(AssertionError, match="unexplained row diff"):
        written_during_window(tmp_path, script, floor)
    line = next(x for x in capsys.readouterr().out.splitlines() if "row diffs" in x)
    diffs = json.loads(line.split(": ", 1)[1])
    assert [t for t, d in diffs.items() if d["unexplained"]] == tables, diffs


def finish_scheduled_run(runs):
    run = runs.queue("schedule", schedule="prune-changes")
    runs.transition(run, "running")
    runs.transition(run, "succeeded")


@pytest.mark.parametrize("domain_write", [False, True])
def test_a_scheduled_run_during_the_window_changes_only_volatile_tables(
    tmp_path, monkeypatch, domain_write
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path / "data"))
    manifest = Manifest("tasks", "/tasks", 8105, tmp_path, run_retention=2)
    runs = Runs(manifest)
    for _ in range(2):  # at the keep limit: the next finish prunes a receipt
        finish_scheduled_run(runs)
    db, pre = migrated(tmp_path)
    stopped = datetime.now(UTC)
    finish_scheduled_run(runs)
    with closing(sqlite3.connect(db)) as c, c:
        assert c.execute("SELECT min(id) FROM run_receipts").fetchone() == (2,)
        if domain_write:
            c.execute("UPDATE tickets SET title = 'two'")
    post = deploy.capture(db)
    if domain_write:
        with pytest.raises(AssertionError, match="unexplained row diff"):
            deploy.verify(pre, post, stopped, db, ADDED)
    else:
        diffs = deploy.verify(pre, post, stopped, db, ADDED)
        assert not any(d["unexplained"] for d in diffs.values()), diffs


def test_volatile_tables_are_the_tables_runs_creates(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path / "data"))
    Runs(Manifest("tasks", "/tasks", 8105, tmp_path)).queue("manual")
    db = tmp_path / "data/tasks/tasks.db"
    with closing(sqlite3.connect(db)) as c:
        sql = "SELECT name FROM sqlite_schema WHERE type='table' AND name!='sqlite_sequence'"
        assert {n for (n,) in c.execute(sql)} == deploy.VOLATILE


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


def test_verify_snapshot_accepts_a_relative_path(tmp_path, monkeypatch, capsys):
    db, _ = migrated(tmp_path)
    (tmp_path / "snaps").mkdir()
    deploy.make_snapshot(db, deploy.capture(db), tmp_path / "snaps", "s", {})
    monkeypatch.chdir(tmp_path)
    assert deploy.main(["verify-snapshot", "snaps/s"]) == 0
    assert "snapshot matches its manifest" in capsys.readouterr().out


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


def lsof_reports(monkeypatch, listener, lock_holders):
    """lsof is macOS-only: answer the port, scheduler.lock and db queries."""
    real_run = deploy.run

    def run(*args, **kwargs):
        if args[0] != "/usr/sbin/lsof":
            return real_run(*args, **kwargs)
        if any(a.startswith("-iTCP:") for a in args):
            out = listener
        elif args[-1].endswith("scheduler.lock"):
            out = "\n".join(lock_holders)
        else:
            out = ""
        return subprocess.CompletedProcess(args, 0 if out else 1, out, "")

    monkeypatch.setattr(deploy, "run", run)


def driver(tmp_path, port):
    repo = tmp_path / "repo"
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    subprocess.run([*git, "checkout", "-q", "--detach"], check=True)
    sha = subprocess.run(
        [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    (tmp_path / "snaps").mkdir()
    return deploy.Deploy(
        **dict.fromkeys(["tasks_origin", "project", "ticket"]),
        target=sha,
        rollback=sha,
        repo=repo,
        snapshots=tmp_path / "snaps",
        db=tmp_path / "data/tasks/tasks.db",
        port=port,
        gateways=[],
        up=[],
        down=[sys.executable, "-c", ""],
        log_dir=tmp_path,
        local=True,
        added={("table", "next_release")},  # the real app already has saved_views
    )


@pytest.mark.parametrize("holders", [["4242"], ["4243"], ["4242", "4243"]])
def test_preflight_lets_only_the_running_tasks_hold_its_lock(
    tmp_path, origin, monkeypatch, holders
):
    lsof_reports(monkeypatch, "4242", holders)  # 4242 is the tasks listener
    d = driver(tmp_path, int(origin.rsplit(":", 1)[1]))
    if holders == ["4242"]:
        d.preflight()
    else:
        with pytest.raises(AssertionError, match="scheduler.lock held by"):
            d.preflight()


@pytest.mark.parametrize(
    "change",
    [
        "",
        "CREATE INDEX stray ON tickets (title);",
        "ALTER TABLE tickets ADD COLUMN stray TEXT;",
    ],
    ids=["unchanged", "an object added", "an object changed"],
)
def test_a_release_without_schema_changes_needs_no_added(
    tmp_path, origin, monkeypatch, change
):
    lsof_reports(monkeypatch, "4242", ["4242"])
    port = origin.rsplit(":", 1)[1]
    d = driver(tmp_path, int(port))
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path / "data"))
    argv = ["--repo", str(d.repo), "--target", d.target, "--rollback", d.rollback]
    argv += ["--snapshots", str(d.snapshots), "--local", "--port", port]
    assert deploy.main([*argv, "--tasks-origin", origin]) == 0  # preflight only
    pre = deploy.capture(d.db, live=True)
    stopped = datetime.now(UTC)
    with closing(sqlite3.connect(d.db)) as c:
        c.executescript(change)
    post = deploy.capture(d.db, live=True, base=pre)
    if not change:
        assert deploy.verify(pre, post, stopped, d.db, frozenset()) == {}
        return
    with pytest.raises(AssertionError, match="stray|schema sql changed"):
        deploy.verify(pre, post, stopped, d.db, frozenset())


def test_stop_requires_scheduler_lock_released(tmp_path, monkeypatch):
    with closing(socket.socket()) as s:  # a free port: nothing listens there
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    lsof_reports(monkeypatch, "", ["4243"])
    with pytest.raises(AssertionError, match="scheduler.lock held by"):
        driver(tmp_path, port).stop()


GROW = """
    ALTER TABLE tickets ADD COLUMN closed_at TEXT;
    ALTER TABLE tickets ADD COLUMN closed_by TEXT;
"""
GROWN = {("tickets", "closed_at"), ("tickets", "closed_by")}


def test_verify_accepts_exactly_the_added_columns(tmp_path):
    db, pre = migrated(tmp_path, GROW)
    post = deploy.capture(db, base=pre)
    assert post["tables"]["tickets"]["hash"] == pre["tables"]["tickets"]["hash"]
    assert deploy.verify(pre, post, datetime.now(UTC), db, ADDED, GROWN) == {}


def rebuilt_tickets(constraint):
    """tickets with the grown columns, rebuilt so only its sql text differs."""
    return f"""
        CREATE TABLE rebuilt (
            id TEXT PRIMARY KEY, title TEXT, updated_at TEXT, arc_id TEXT, deleted_at TEXT,
            trash_batch_id TEXT, closed_at TEXT, closed_by TEXT, {constraint}
        );
        INSERT INTO rebuilt(rowid, id, title, updated_at, arc_id)
            SELECT rowid, id, title, updated_at, arc_id FROM tickets;
        DROP TABLE tickets;
        ALTER TABLE rebuilt RENAME TO tickets;
    """


# Each expansion the driver must refuse: (migration script, expected columns, message).
REFUSED = {
    "a declared column missing": (
        "ALTER TABLE tickets ADD COLUMN closed_at TEXT;",
        GROWN,
        "tickets: added",
    ),
    "an undeclared column": (
        GROW + "ALTER TABLE tickets ADD COLUMN x TEXT;",
        GROWN,
        "tickets: added",
    ),
    "a column on an undeclared table": (
        GROW + "ALTER TABLE events ADD COLUMN x TEXT;",
        GROWN,
        "pre-existing schema sql changed",
    ),
    "a column with a default": (
        GROW.replace("closed_at TEXT", "closed_at TEXT DEFAULT 'x'"),
        GROWN,
        "not plain",
    ),
    "an added column set": (
        GROW + "UPDATE tickets SET closed_by = 'b';",
        GROWN,
        "added column set",
    ),
    "an old column changed over the pre columns": (
        GROW + "UPDATE tickets SET title = 'two';",
        GROWN,
        "unexplained row diff",
    ),
    "sql changed beyond the added columns": (
        rebuilt_tickets("UNIQUE(id,title)"),
        GROWN,
        "sql changed beyond the added columns",
    ),
    "a row in an added table": (
        "INSERT INTO saved_views(id) VALUES ('v');",
        frozenset(),
        "added table saved_views has rows",
    ),
}


@pytest.mark.parametrize("case", REFUSED.values(), ids=REFUSED)
def test_verify_refuses_anything_but_plain_added_columns(tmp_path, case):
    script, columns, message = case
    db, pre = migrated(tmp_path, script)
    post = deploy.capture(db, base=pre)
    with pytest.raises(AssertionError, match=message):
        deploy.verify(pre, post, datetime.now(UTC), db, ADDED, columns)


def test_verify_refuses_rows_not_hashed_over_the_pre_columns(tmp_path):
    db, pre = migrated(tmp_path, GROW)
    with pytest.raises(AssertionError, match="not hashed over the pre columns"):
        deploy.verify(pre, deploy.capture(db), datetime.now(UTC), db, ADDED, GROWN)


# What the trash schema release adds to a tasks.db: the deploy's --added and --added-columns.
TRASH_ADDED = {
    ("table", "task_trash_batches"),
    ("index", "sqlite_autoindex_task_trash_batches_1"),
    *(("index", f"{t}_trash") for t in ("projects", "arcs", "tickets", "docs")),
}
TRASH_COLUMNS = {("projects", "trash_batch_id")} | {
    (t, c)
    for t in ("arcs", "tickets", "docs")
    for c in ("deleted_at", "trash_batch_id")
}


def test_the_trash_migration_passes_verify_with_its_deploy_arguments(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path / "data"))
    storage.initialize()
    db = tmp_path / "data/tasks/tasks.db"
    with closing(sqlite3.connect(db)) as c, c:  # back to the shape before trash
        for kind, name in TRASH_ADDED - {
            ("index", "sqlite_autoindex_task_trash_batches_1")
        }:
            c.execute(f"DROP {kind.upper()} {name}")
        for table, column in sorted(TRASH_COLUMNS):
            c.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    pre = deploy.capture(db)
    storage.initialize()
    post = deploy.capture(db, base=pre)
    assert (
        deploy.verify(pre, post, datetime.now(UTC), db, TRASH_ADDED, TRASH_COLUMNS)
        == {}
    )


@pytest.mark.parametrize("value", ["tickets", "tickets:", ":a", "tickets:a,"])
def test_added_columns_must_be_table_colon_columns(value, capsys):
    argv = ["--target", "0" * 40, "--rollback", "1" * 40, "--snapshots", "/nonexistent"]
    with pytest.raises(SystemExit) as exit:
        deploy.main([*argv, "--added", "table:x", "--added-columns", value])
    assert exit.value.code == 2 and "expected TABLE:COL" in capsys.readouterr().err
