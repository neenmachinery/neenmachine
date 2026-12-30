import io
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Thread

import pytest
from fastapi.testclient import TestClient
from nm_svc_activity import neenmachine
from nm_svc_tasks import storage
from nm_svc_tasks.app import app
from nm_svc_tasks.model import (
    ArcCreate,
    ArcPatch,
    Author,
    DocCreate,
    DocPatch,
    ProjectCreate,
    ProjectPatch,
    TicketCreate,
    TicketPatch,
    ViewCreate,
    ViewPatch,
)

API = "/tasks/api"
CHANGES = f"{API}/changes"
EVENTS = f"{API}/events"
LOCAL = Author("local")
OLD = "2020-01-01T00:00:00.000000Z"


@pytest.fixture
def database(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    return tmp_path / "tasks" / "tasks.db"


@pytest.fixture
def client(database):
    with TestClient(app) as client:
        yield client


def read(client, path, **params):
    response = client.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def drain(client, after):
    items = []
    while True:
        page = read(client, CHANGES, after=after)
        assert not page["reset_required"]
        items += page["items"]
        after = page["next_cursor"]
        if not page["has_more"]:
            return items, after


def shape(items):
    return [(c["entity_type"], c["op"], c["version"]) for c in items]


def test_every_mutation_appends_one_change_per_entity(client):
    start = read(client, CHANGES)
    assert start == {
        "items": [],
        "next_cursor": 0,
        "has_more": False,
        "reset_required": False,
    }
    project = storage.create_project(ProjectCreate(key="NM", name="Machine"), LOCAL)
    arc = storage.create_arc("NM", ArcCreate(title="arc"), LOCAL)
    ticket = storage.create_ticket(
        "NM", TicketCreate(title="one", arc_id=arc["id"]), LOCAL
    )
    storage.update_ticket("NM-1", TicketPatch(version=1, status="done"), LOCAL)
    added = storage.add_comment("NM-1", "hi", LOCAL)
    storage.update_arc(arc["id"], ArcPatch(version=1, title="renamed"), LOCAL)
    storage.trash_arc(arc["id"], 2, LOCAL)
    doc = storage.create_doc("NM", DocCreate(title="doc"), LOCAL)
    doc = storage.update_doc(
        doc["id"], DocPatch(updated_at=doc["updated_at"], title="d2"), LOCAL
    )
    storage.trash_doc(doc["id"], doc["updated_at"], LOCAL)
    storage.update_project("NM", ProjectPatch(version=1, name="M2"), LOCAL)
    storage.create_ticket("NM", TicketCreate(title="two"), LOCAL)
    storage.add_comment("NM-2", "kept until the project goes", LOCAL)
    storage.trash_ticket("NM-1", 3, LOCAL)
    storage.create_doc("NM", DocCreate(title="doc 2"), LOCAL)
    storage.create_arc("NM", ArcCreate(title="arc 2"), LOCAL)
    storage.trash_project("NM", 2, LOCAL)

    items, cursor = drain(client, 0)
    assert [c["id"] for c in items] == list(range(1, len(items) + 1))
    assert cursor == len(items)
    assert shape(items) == [
        ("project", "create", 1),
        ("arc", "create", 1),
        ("ticket", "create", 1),
        ("ticket", "update", 2),
        ("comment", "create", None),
        ("ticket", "update", 3),
        ("arc", "update", 2),
        ("arc", "trash", None),  # its ticket keeps arc_id and shows unassigned
        ("doc", "create", None),
        ("doc", "update", None),
        ("doc", "trash", None),
        ("project", "update", 2),
        ("ticket", "create", 1),
        ("comment", "create", None),
        ("ticket", "update", 2),
        ("ticket", "trash", None),  # NM-1's comment stays with it in Trash
        ("doc", "create", None),
        ("arc", "create", 1),
        ("ticket", "trash", None),  # the project takes only its active children
        ("doc", "trash", None),
        ("arc", "trash", None),
        ("project", "trash", None),
    ]
    assert {c["project_id"] for c in items} == {project["id"]}
    assert items[2]["entity_id"] == ticket["id"] == items[15]["entity_id"]
    assert items[1]["entity_id"] == arc["id"] == items[7]["entity_id"]
    assert added["comment"]["id"] == items[4]["entity_id"]
    assert all(c["occurred_at"].endswith("Z") for c in items)


WRITES = {
    "project create": lambda ids: storage.create_project(
        ProjectCreate(key="OT", name="Other"), LOCAL
    ),
    "project update": lambda ids: storage.update_project(
        "NM", ProjectPatch(version=1, name="x"), LOCAL
    ),
    "project delete": lambda ids: storage.trash_project("NM", 1, LOCAL),
    "arc create": lambda ids: storage.create_arc("NM", ArcCreate(title="a"), LOCAL),
    "arc update": lambda ids: storage.update_arc(
        ids["arc"], ArcPatch(version=1, title="b"), LOCAL
    ),
    "arc delete": lambda ids: storage.trash_arc(ids["arc"], 1, LOCAL),
    "ticket create": lambda ids: storage.create_ticket(
        "NM", TicketCreate(title="t", labels=["x"]), LOCAL
    ),
    "ticket update": lambda ids: storage.update_ticket(
        "NM-1", TicketPatch(version=2, title="u", labels=["y"]), LOCAL
    ),
    "ticket delete": lambda ids: storage.trash_ticket("NM-1", 2, LOCAL),
    "comment create": lambda ids: storage.add_comment("NM-1", "c", LOCAL),
    "doc create": lambda ids: storage.create_doc("NM", DocCreate(title="d"), LOCAL),
    "doc update": lambda ids: storage.update_doc(
        ids["doc"], DocPatch(updated_at=ids["doc_at"], title="e"), LOCAL
    ),
    "doc delete": lambda ids: storage.trash_doc(ids["doc"], ids["doc_at"], LOCAL),
    "view create": lambda ids: storage.create_view(ViewCreate(name="w"), LOCAL),
    "view update": lambda ids: storage.update_view(
        "v", ViewPatch(version=1, name="renamed"), LOCAL
    ),
    "view delete": lambda ids: storage.delete_view("v", 1),
}


@pytest.mark.parametrize("write", WRITES)
def test_a_failed_change_append_rolls_back_the_mutation(client, database, write):
    storage.create_project(ProjectCreate(key="NM", name="Machine"), LOCAL)
    arc = storage.create_arc("NM", ArcCreate(title="arc"), LOCAL)
    storage.create_ticket("NM", TicketCreate(title="t", arc_id=arc["id"]), LOCAL)
    storage.add_comment("NM-1", "first", LOCAL)
    doc = storage.create_doc("NM", DocCreate(title="d"), LOCAL)
    storage.create_view(ViewCreate(name="v", filter={"project": "NM"}), LOCAL)
    ids = {"arc": arc["id"], "doc": doc["id"], "doc_at": doc["updated_at"]}
    tables = (
        "saved_views",
        "projects",
        "arcs",
        "tickets",
        "ticket_labels",
        "comments",
        "docs",
        "events",
        "task_changes",
    )
    with closing(sqlite3.connect(database)) as db:

        def snapshot():
            return {t: db.execute(f"SELECT * FROM {t}").fetchall() for t in tables}

        before = snapshot()
        db.execute(
            "CREATE TRIGGER break_changes BEFORE INSERT ON task_changes "
            "BEGIN SELECT RAISE(ABORT, 'changes failed'); END"
        )
        db.commit()
        with pytest.raises(sqlite3.IntegrityError, match="changes failed"):
            WRITES[write](ids)
        assert snapshot() == before
        db.execute("DROP TRIGGER break_changes")
        db.commit()
        # The same write succeeds once the feed accepts rows, so the trigger was the only cause.
        WRITES[write](ids)
        assert len(snapshot()["task_changes"]) > len(before["task_changes"])


def test_burst_of_1000_changes_drains_without_gaps_duplicates_or_resets(client):
    storage.create_project(ProjectCreate(key="NM", name="Machine"), LOCAL)
    _, cursor = drain(client, 0)
    seen = []

    def write():
        for i in range(1000):
            storage.create_ticket("NM", TicketCreate(title=f"t{i}"), LOCAL)

    started = time.monotonic()
    with ThreadPoolExecutor(1) as pool:
        writer = pool.submit(write)
        while not writer.done() or (not writer.exception() and len(seen) < 1000):
            items, cursor = drain(client, cursor)
            seen += items
            assert time.monotonic() - started < 60, "drain fell behind 1,000/minute"
        writer.result()
    ids = [c["id"] for c in seen]
    assert ids == list(range(2, 1002))
    assert len({c["entity_id"] for c in seen}) == 1000


def age(database, table, column):
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(f"UPDATE {table} SET {column} = ?", (OLD,))


def test_expired_cursor_requires_reset_to_the_high_water(client, database):
    storage.create_project(ProjectCreate(key="NM", name="Machine"), LOCAL)
    for i in range(3):
        storage.create_doc("NM", DocCreate(title=f"d{i}"), LOCAL)
    age(database, "task_changes", "occurred_at")
    storage.create_doc("NM", DocCreate(title="fresh"), LOCAL)
    assert storage.prune_changes() == 4
    reset = {"items": [], "next_cursor": 5, "has_more": False, "reset_required": True}
    for after in (0, 3, 6, 99):
        assert read(client, CHANGES, after=after) == reset
    (fresh,) = read(client, CHANGES, after=4)["items"]
    assert fresh["id"] == 5
    assert read(client, CHANGES, after=5)["items"] == []
    # Ids are never reused after every row is pruned.
    age(database, "task_changes", "occurred_at")
    assert storage.prune_changes() == 1
    assert read(client, CHANGES)["next_cursor"] == 5
    assert read(client, CHANGES, after=5)["reset_required"] is False
    storage.create_doc("NM", DocCreate(title="next"), LOCAL)
    assert [c["id"] for c in read(client, CHANGES, after=5)["items"]] == [6]
    for after in ("-1", "x", "9223372036854775808"):
        response = client.get(CHANGES, params={"after": after})
        assert response.status_code == 400 and response.json()["code"] == "bad_cursor"
    assert client.get(CHANGES, params={"limit": 201}).status_code == 422


def test_pruning_yields_to_writers(client, database, monkeypatch):
    with closing(sqlite3.connect(database)) as db, db:
        db.executemany(
            "INSERT INTO task_changes(entity_type, entity_id, project_id, op, occurred_at)"
            " VALUES ('doc', ?, 'p', 'create', ?)",
            ((str(i), OLD) for i in range(3000)),
        )
    storage.create_project(ProjectCreate(key="NM", name="Machine"), LOCAL)
    with closing(sqlite3.connect(database)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        assert storage.prune_changes() == 0
        assert time.monotonic() - started < 1
    monkeypatch.setattr(storage, "PRUNE_BATCH", 50)
    pruned = []
    pruner = Thread(target=lambda: pruned.append(storage.prune_changes()))
    pruner.start()
    try:
        for i in range(30):
            storage.create_doc("NM", DocCreate(title=f"d{i}"), LOCAL)
    finally:
        pruner.join(30)
    assert pruned
    # The pruner may have yielded part way; a second run finishes the backlog.
    storage.prune_changes()
    with closing(sqlite3.connect(database)) as db:
        kinds = db.execute(
            "SELECT entity_type FROM task_changes ORDER BY id"
        ).fetchall()
    assert kinds == [("project",)] + [("doc",)] * 30


def test_changes_leave_the_activity_outbox_and_its_poller_unchanged(
    client, database, monkeypatch
):
    with closing(sqlite3.connect(database)) as db:
        outbox_schema = db.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'events'"
        ).fetchone()
    storage.create_project(ProjectCreate(key="NM", name="Machine"), LOCAL)
    storage.create_ticket("NM", TicketCreate(title="one"), LOCAL)
    storage.update_ticket("NM-1", TicketPatch(version=1, status="done"), LOCAL)
    storage.add_comment("NM-1", "hi", LOCAL)
    events = read(client, EVENTS)
    assert [e["kind"] for e in events["events"]] == [
        "ticket_created",
        "ticket_status_changed",
        "ticket_commented",
    ]

    class Loopback:
        def __init__(self, host, port, timeout):
            pass

        def request(self, method, path):
            response = client.request(method, path)
            self.response = io.BytesIO(response.content)
            self.response.status = response.status_code

        def getresponse(self):
            return self.response

        def close(self):
            pass

    monkeypatch.setattr(neenmachine.http.client, "HTTPConnection", Loopback)
    polled, after = neenmachine._poll_tasks(0)
    assert after == 3 and [e.kind for e in polled] == [
        e["kind"] for e in events["events"]
    ]
    assert polled[1].extra == {
        "ticket": "NM-1",
        "project": "NM",
        "from_status": "backlog",
        "to_status": "done",
    }
    assert polled[2].extra["from_status"] is None

    # Change-only writes, every change kind, then aged events and changes are pruned.
    arc = storage.create_arc("NM", ArcCreate(title="a"), LOCAL)
    storage.update_arc(arc["id"], ArcPatch(version=1, title="b"), LOCAL)
    doc = storage.create_doc("NM", DocCreate(title="d"), LOCAL)
    storage.trash_doc(doc["id"], doc["updated_at"], LOCAL)
    storage.update_project("NM", ProjectPatch(version=1, name="M"), LOCAL)
    storage.update_ticket("NM-1", TicketPatch(version=3, title="renamed"), LOCAL)
    storage.trash_arc(arc["id"], 2, LOCAL)
    view = storage.create_view(ViewCreate(name="mine"), LOCAL)
    storage.update_view(
        view["id"], ViewPatch(version=1, filter={"view": "active"}), LOCAL
    )
    storage.delete_view(view["id"], 2)
    age(database, "events", "occurred_at")
    aged = read(client, EVENTS)
    age(database, "task_changes", "occurred_at")
    assert storage.prune_changes() > 0
    assert read(client, EVENTS) == aged
    assert read(client, EVENTS, after=3) == {
        "events": [],
        "next_after": 3,
        "has_more": False,
    }
    assert [e.kind for e in neenmachine._poll_tasks(3)[0]] == []

    storage.create_ticket("NM", TicketCreate(title="two"), LOCAL)
    polled, after = neenmachine._poll_tasks(3)
    assert after == 4 and [e.kind for e in polled] == ["ticket_created"]
    with closing(sqlite3.connect(database)) as db:
        assert (
            db.execute("SELECT sql FROM sqlite_master WHERE name = 'events'").fetchone()
            == outbox_schema
        )
        assert db.execute("SELECT count(1) FROM events").fetchone()[0] == 4


def test_ticket_list_answers_which_new_tickets_it_holds(client):
    storage.create_project(ProjectCreate(key="NM", name="Machine"), LOCAL)
    ids = [
        storage.create_ticket("NM", TicketCreate(title=f"t{n}", status=s), LOCAL)["id"]
        for n, s in enumerate(("todo", "done", "todo"))
    ]
    tickets = f"{API}/tickets"
    held = read(client, tickets, status="todo", id=",".join(ids))
    assert [t["id"] for t in held["items"]] == [ids[2], ids[0]]
    first = read(client, tickets, status="todo", limit=1)
    beyond = read(
        client, tickets, status="todo", id=",".join(ids), cursor=first["next_cursor"]
    )
    assert [t["id"] for t in beyond["items"]] == [ids[0]]
    for bad in (
        "",
        "x",
        ",".join([ids[0]] * 2 + ["A" * 32]),
        ",".join(f"{n:032x}" for n in range(201)),
    ):
        response = client.get(tickets, params={"id": bad})
        assert response.status_code == 422, bad


def test_restore_rows_carry_the_current_version(client):
    """A tab that reads update v2, trash and restore in one page must land on v2."""
    storage.create_project(ProjectCreate(key="NM", name="Machine"), LOCAL)
    storage.create_ticket("NM", TicketCreate(title="one"), LOCAL)
    after = read(client, CHANGES)["next_cursor"]
    storage.update_ticket("NM-1", TicketPatch(version=1, title="two"), LOCAL)
    batch = client.delete(f"{API}/tickets/NM-1", params={"version": 2}).json()
    client.post(f"{API}/trash/{batch['id']}/restore")
    page = read(client, CHANGES, after=after)
    assert shape(page["items"]) == [
        ("ticket", "update", 2),
        ("ticket", "trash", None),
        ("ticket", "restore", 2),
    ]
