import contextlib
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
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from nm_core.manifest import Manifest
from nm_core.runs import Runs
from nm_svc_tasks import storage
from nm_svc_tasks.model import (
    ArcCreate,
    ArcPatch,
    Author,
    BulkTicket,
    BulkTicketChanges,
    DocCreate,
    DocPatch,
    Link,
    ProjectCreate,
    ProjectPatch,
    TicketBulkEdit,
    TicketCreate,
    TicketPatch,
    ViewCreate,
    ViewPatch,
)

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


LOCAL = Author("local")


def seeded(tmp_path, monkeypatch):
    """Project NM: arc with NM-1 (labels, links, a comment) and NM-2, a doc, and a saved view."""
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path / "data"))
    storage.initialize()
    storage.create_project(ProjectCreate(key="NM", name="Machine"), LOCAL)
    arc = storage.create_arc("NM", ArcCreate(title="arc"), LOCAL)["id"]
    for title in ("one", "two"):
        ticket = TicketCreate(
            title=title, arc_id=arc, labels=["ux"], links=[Link(url="https://a.test")]
        )
        storage.create_ticket("NM", ticket, LOCAL)
    storage.add_comment("NM-1", "hi", LOCAL)
    doc = storage.create_doc("NM", DocCreate(title="doc"), LOCAL)["id"]
    view = storage.create_view(ViewCreate(name="mine"), LOCAL)["id"]
    return SimpleNamespace(arc=arc, doc=doc, view=view)


def version(key):
    return storage.get_ticket(key)["version"]


def trash(s, kind):
    """Trash one seeded entity; returns its batch id."""
    return {
        "project": lambda: storage.trash_project(
            "NM", storage.get_project("NM")["version"], LOCAL
        ),
        "arc": lambda: storage.trash_arc(
            s.arc, storage.get_arc(s.arc)["version"], LOCAL
        ),
        "ticket": lambda: storage.trash_ticket("NM-1", version("NM-1"), LOCAL),
        "doc": lambda: storage.trash_doc(
            s.doc, storage.get_doc(s.doc)["updated_at"], LOCAL
        ),
    }[kind]()["id"]


def purge_arc(s):
    trash(
        s, "ticket"
    )  # its arc_id is nulled by the arc purge with no ticket change row
    return partial(storage.purge_trash_batch, trash(s, "arc"))


def delete_project(s):
    trash(s, "doc")  # the delete drops this child's batch
    return lambda: storage.delete_project(
        "NM", storage.get_project("NM")["version"], LOCAL
    )


# Every public storage mutation: name -> (the seeded state -> the write made after stop).
MUTATIONS = {
    "project create": lambda s: partial(
        storage.create_project, ProjectCreate(key="OT", name="other"), LOCAL
    ),
    "project update": lambda s: (
        lambda: storage.update_project(
            "NM",
            ProjectPatch(version=storage.get_project("NM")["version"], name="m"),
            LOCAL,
        )
    ),
    "project delete": delete_project,
    "arc create": lambda s: partial(
        storage.create_arc, "NM", ArcCreate(title="b"), LOCAL
    ),
    "arc update": lambda s: (
        lambda: storage.update_arc(
            s.arc, ArcPatch(version=storage.get_arc(s.arc)["version"], title="b"), LOCAL
        )
    ),
    "arc delete": lambda s: (
        lambda: storage.delete_arc(s.arc, storage.get_arc(s.arc)["version"])
    ),
    "ticket create": lambda s: partial(
        storage.create_ticket,
        "NM",
        TicketCreate(title="three", arc_id=s.arc, labels=["a"], links=[]),
        LOCAL,
    ),
    "ticket update": lambda s: (
        lambda: storage.update_ticket(
            "NM-1",
            TicketPatch(
                version=version("NM-1"),
                status="todo",
                labels=["b"],
                links=[],
                arc_id=None,
            ),
            LOCAL,
        )
    ),
    "ticket delete": lambda s: lambda: storage.delete_ticket("NM-1", version("NM-1")),
    "doc create": lambda s: partial(
        storage.create_doc, "NM", DocCreate(title="b"), LOCAL
    ),
    "doc update": lambda s: (
        lambda: storage.update_doc(
            s.doc,
            DocPatch(updated_at=storage.get_doc(s.doc)["updated_at"], body="b"),
            LOCAL,
        )
    ),
    "doc delete": lambda s: (
        lambda: storage.delete_doc(s.doc, storage.get_doc(s.doc)["updated_at"])
    ),
    "comment": lambda s: partial(storage.add_comment, "NM-1", "again", LOCAL),
    "bulk edit": lambda s: (
        lambda: storage.bulk_edit_tickets(
            TicketBulkEdit(
                tickets=[
                    BulkTicket(key=k, version=version(k)) for k in ("NM-1", "NM-2")
                ],
                changes=BulkTicketChanges(status="done", add_labels=["b"], arc_id=None),
            ),
            LOCAL,
        )
    ),
    "view create": lambda s: partial(storage.create_view, ViewCreate(name="b"), LOCAL),
    "view update": lambda s: (
        lambda: storage.update_view(
            s.view,
            ViewPatch(version=storage.get_view(s.view)["version"], name="b"),
            LOCAL,
        )
    ),
    "view delete": lambda s: (
        lambda: storage.delete_view(s.view, storage.get_view(s.view)["version"])
    ),
    **{
        f"{kind} {op}": write
        for kind in ("project", "arc", "ticket", "doc")
        for op, write in {
            "trash": lambda s, kind=kind: partial(trash, s, kind),
            "restore": lambda s, kind=kind: partial(
                storage.restore_trash, trash(s, kind)
            ),
            "purge": (
                purge_arc
                if kind == "arc"
                else lambda s, kind=kind: partial(
                    storage.purge_trash_batch, trash(s, kind)
                )
            ),
        }.items()
    },
}

# What else the window may do to the change rows the mutation wrote after stop.
PROOF = {
    "kept": "",
    "missing": "DELETE FROM task_changes WHERE occurred_at >= :after",
    "stamped before stop": "UPDATE task_changes SET occurred_at = :before"
    " WHERE occurred_at >= :after",
    "for another entity": "UPDATE task_changes SET entity_id = 'other',"
    " project_id = 'other' WHERE occurred_at >= :after",
}
# Change rows explain only the domain tables; these follow from the change rows themselves.
DERIVED = {"task_changes", "sqlite_sequence"}


def window(tmp_path, monkeypatch, capsys, mutation, sql=""):
    """Run `mutation` after stop, then `sql`; verify. Returns the unexplained rows per table."""
    db = tmp_path / "data/tasks/tasks.db"
    write = MUTATIONS[mutation](seeded(tmp_path, monkeypatch))
    pre = deploy.capture(db)
    stopped = datetime.now(UTC)
    write()
    with closing(sqlite3.connect(db)) as c, c:
        before = deploy.iso(stopped - timedelta(seconds=1))
        for statement in filter(str.strip, sql.split(";")):
            c.execute(statement, {"after": deploy.iso(stopped), "before": before})
    with contextlib.suppress(AssertionError):
        deploy.verify(pre, deploy.capture(db), stopped, db, frozenset())
    line = next(x for x in capsys.readouterr().out.splitlines() if "row diffs" in x)
    return json.loads(line.split(": ", 1)[1])


@pytest.mark.parametrize("proof", PROOF)
@pytest.mark.parametrize("mutation", MUTATIONS)
def test_every_mutation_in_the_window_passes_verify_only_with_its_change_rows(
    tmp_path, monkeypatch, capsys, mutation, proof
):
    diffs = window(tmp_path, monkeypatch, capsys, mutation, PROOF[proof])
    domain = {t: d for t, d in diffs.items() if t not in DERIVED}
    assert domain, diffs
    if proof == "kept":
        assert not any(d["unexplained"] for d in diffs.values()), diffs
    else:  # every domain row the mutation changed is unexplained without its own change rows
        assert all(d["unexplained"] == d["changed"] for d in domain.values()), diffs


# A write the mutation never makes stays unexplained, even next to its change rows (a change
# row for the owner with another op, or a change row stamped before stop):
# (the mutation, sql the service never runs with it, the table that must stay unexplained).
FOREIGN = {
    "project trash keeps its events": (
        "project trash",
        "DELETE FROM events WHERE project_key = 'NM'",
        "events",
    ),
    "ticket trash keeps its events": (
        "ticket trash",
        "DELETE FROM events WHERE ticket_key = 'NM-1'",
        "events",
    ),
    "ticket trash keeps its comments": (
        "ticket trash",
        "DELETE FROM comments",
        "comments",
    ),
    "ticket trash keeps its labels": (
        "ticket trash",
        "DELETE FROM ticket_labels WHERE ticket_id = (SELECT id FROM tickets WHERE number = 1)",
        "ticket_labels",
    ),
    "arc update keeps its tickets": (
        "arc update",
        "UPDATE tickets SET arc_id = NULL",
        "tickets",
    ),
    "doc update keeps its batch": (
        "doc update",
        (
            "INSERT INTO task_trash_batches(id, root_type, root_id, deleted_at)"
            " VALUES ('b', 'doc', (SELECT id FROM docs), :after)"
        ),
        "task_trash_batches",
    ),
    "ticket update leaves its project counter": (
        "ticket update",
        "UPDATE projects SET next_ticket_number = 9",
        "projects",
    ),
    "ticket update keeps old change rows old": (
        "ticket update",
        (
            "INSERT INTO task_changes(entity_type, entity_id, project_id, op, occurred_at)"
            " VALUES ('ticket', 'x', 'x', 'update', :before)"
        ),
        "task_changes",
    ),
}


@pytest.mark.parametrize("case", FOREIGN.values(), ids=FOREIGN)
def test_a_write_the_mutation_does_not_make_stays_unexplained(
    tmp_path, monkeypatch, capsys, case
):
    mutation, sql, table = case
    diffs = window(tmp_path, monkeypatch, capsys, mutation, sql)
    assert [t for t, d in diffs.items() if d["unexplained"]] == [table], diffs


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


# The trash author release adds only these: --added-columns task_trash_batches:deleted_by,deleted_login
AUTHOR_COLUMNS = {("task_trash_batches", c) for c in ("deleted_by", "deleted_login")}


def test_the_trash_author_migration_passes_verify_with_its_deploy_argument(
    tmp_path, monkeypatch
):
    s = seeded(tmp_path, monkeypatch)
    trash(s, "doc")
    db = tmp_path / "data/tasks/tasks.db"
    with closing(sqlite3.connect(db)) as c, c:  # back to the shape before authors
        for _, column in sorted(AUTHOR_COLUMNS):
            c.execute(f"ALTER TABLE task_trash_batches DROP COLUMN {column}")
    pre = deploy.capture(db)
    storage.initialize()
    post = deploy.capture(db, base=pre)
    assert (
        deploy.verify(pre, post, datetime.now(UTC), db, frozenset(), AUTHOR_COLUMNS)
        == {}
    )
    assert storage.list_trash("", 10, 0)["items"][0]["deleted_by"] is None


@pytest.mark.parametrize("value", ["tickets", "tickets:", ":a", "tickets:a,"])
def test_added_columns_must_be_table_colon_columns(value, capsys):
    argv = ["--target", "0" * 40, "--rollback", "1" * 40, "--snapshots", "/nonexistent"]
    with pytest.raises(SystemExit) as exit:
        deploy.main([*argv, "--added", "table:x", "--added-columns", value])
    assert exit.value.code == 2 and "expected TABLE:COL" in capsys.readouterr().err
