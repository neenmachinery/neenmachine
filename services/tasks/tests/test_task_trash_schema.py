"""Trash schema compatibility: tombstoned rows exist but no active read, count or lookup sees them."""

import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from nm_svc_tasks import storage
from nm_svc_tasks.app import app

API = "/tasks/api"
GONE = "2026-01-01T00:00:00.000000Z"


@pytest.fixture
def database(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("NM_ALLOWED_LOGINS", raising=False)
    return tmp_path / "tasks" / "tasks.db"


@pytest.fixture
def client(database):
    with TestClient(app) as client:
        yield client


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json() if status != 204 else None


def make(client, path, **body):
    return ok(client.post(f"{API}{path}", json=body), 201)


def tombstone(database, table, row_id):
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(f"UPDATE {table} SET deleted_at = ? WHERE id = ?", (GONE, row_id))


@pytest.fixture
def world(client, database):
    """Project NM with live and trashed children, and a trashed project GONE with live children.
    Every trashed row, and only those, carries HIDDEN in a text field."""
    nm = make(client, "/projects", key="NM", name="Machine")
    arc = make(client, "/projects/NM/arcs", title="Live arc")
    trashed_arc = make(client, "/projects/NM/arcs", title="HIDDEN arc")
    live = make(client, "/projects/NM/tickets", title="Live", arc_id=arc["id"])
    trashed = make(
        client,
        "/projects/NM/tickets",
        title="HIDDEN ticket",
        arc_id=arc["id"],
        status="done",
        labels=["ux"],
    )
    make(client, "/tickets/NM-2/comments", body="HIDDEN comment")
    orphan = make(
        client, "/projects/NM/tickets", title="Orphan", arc_id=trashed_arc["id"]
    )
    make(client, "/projects/NM/docs", title="Live doc")
    trashed_doc = make(client, "/projects/NM/docs", title="HIDDEN doc")
    gone = make(client, "/projects", key="GONE", name="HIDDEN project")
    gone_arc = make(client, "/projects/GONE/arcs", title="HIDDEN gone arc")
    gone_ticket = make(client, "/projects/GONE/tickets", title="HIDDEN gone ticket")
    gone_doc = make(client, "/projects/GONE/docs", title="HIDDEN gone doc")
    view = make(client, "/views", name="All NM", filter={"project": "NM"})
    tombstone(database, "arcs", trashed_arc["id"])
    tombstone(database, "tickets", trashed["id"])
    tombstone(database, "docs", trashed_doc["id"])
    tombstone(database, "projects", gone["id"])
    hidden = [trashed_arc, trashed, trashed_doc, gone, gone_arc, gone_ticket, gone_doc]
    return {
        "nm": nm,
        "arc": arc,
        "live": live,
        "orphan": orphan,
        "view": view,
        "trashed_arc": trashed_arc,
        "trashed": trashed,
        "trashed_doc": trashed_doc,
        "gone_arc": gone_arc,
        "gone_doc": gone_doc,
        "hidden_ids": [row["id"] for row in hidden],
    }


def counts(project):
    return {
        k: project[k]
        for k in ("ticket_count", "open_ticket_count", "doc_count", "arc_count")
    }


def keys(page):
    return sorted(item["key"] for item in page["items"])


def orphan_unassigned(page):
    (orphan,) = [i for i in page["items"] if i["key"] == "NM-3"]
    assert orphan["arc"] is None


# (method, path, json body, status, check on the response): every read path, and every write
# that first looks a row up. Paths and bodies may name fixture values through `w`.
PATHS = {
    "project list": (
        "GET",
        "/projects?archived=all",
        None,
        200,
        lambda r, w: [p["key"] for p in r["items"]] == ["NM"],
    ),
    "project search": (
        "GET",
        "/projects?q=HIDDEN",
        None,
        200,
        lambda r, w: not r["items"],
    ),
    "project detail counts": (
        "GET",
        "/projects/NM",
        None,
        200,
        lambda r, w: (
            counts(r)
            == {
                "ticket_count": 2,
                "open_ticket_count": 2,
                "doc_count": 1,
                "arc_count": 1,
            }
        ),
    ),
    "trashed project": ("GET", "/projects/GONE", None, 404, None),
    "trashed project arcs": ("GET", "/projects/GONE/arcs", None, 404, None),
    "trashed project docs": ("GET", "/projects/GONE/docs", None, 404, None),
    "trashed project tickets": ("GET", "/tickets?project=GONE", None, 404, None),
    "arc list with progress": (
        "GET",
        "/projects/NM/arcs",
        None,
        200,
        lambda r, w: (
            [(a["title"], a["progress"]) for a in r["items"]]
            == [("Live arc", {"done": 0, "total": 1})]
        ),
    ),
    "arc search": (
        "GET",
        "/projects/NM/arcs?q=HIDDEN",
        None,
        200,
        lambda r, w: not r["items"],
    ),
    "trashed arc": ("GET", "/arcs/{trashed_arc}", None, 404, None),
    "arc of trashed project": ("GET", "/arcs/{gone_arc}", None, 404, None),
    "ticket queue": (
        "GET",
        "/tickets",
        None,
        200,
        lambda r, w: keys(r) == ["NM-1", "NM-3"],
    ),
    "ticket search": (
        "GET",
        "/tickets?q=HIDDEN",
        None,
        200,
        lambda r, w: not r["items"],
    ),
    "ticket label": (
        "GET",
        "/tickets?label=ux",
        None,
        200,
        lambda r, w: not r["items"],
    ),
    "ticket status": (
        "GET",
        "/tickets?status=done",
        None,
        200,
        lambda r, w: not r["items"],
    ),
    "ticket membership": (
        "GET",
        "/tickets?id={trashed}",
        None,
        200,
        lambda r, w: not r["items"],
    ),
    "tickets of a live arc": (
        "GET",
        "/tickets?project=NM&arc={arc}",
        None,
        200,
        lambda r, w: keys(r) == ["NM-1"],
    ),
    "unassigned tickets include the trashed arc's": (
        "GET",
        "/tickets?project=NM&arc=none",
        None,
        200,
        lambda r, w: keys(r) == ["NM-3"] and orphan_unassigned(r) is None,
    ),
    "tickets of a trashed arc": ("GET", "/tickets?arc={trashed_arc}", None, 404, None),
    "saved view query": (
        "GET",
        "/tickets?{view_query}",
        None,
        200,
        lambda r, w: keys(r) == ["NM-1", "NM-3"] and orphan_unassigned(r) is None,
    ),
    "ticket detail with trashed arc": (
        "GET",
        "/tickets/NM-3",
        None,
        200,
        lambda r, w: r["arc"] is None,
    ),
    "trashed ticket": ("GET", "/tickets/NM-2", None, 404, None),
    "ticket of trashed project": ("GET", "/tickets/GONE-1", None, 404, None),
    "trashed ticket comments": ("GET", "/tickets/NM-2/comments", None, 404, None),
    "doc list": (
        "GET",
        "/projects/NM/docs",
        None,
        200,
        lambda r, w: [d["title"] for d in r["items"]] == ["Live doc"],
    ),
    "doc search": (
        "GET",
        "/projects/NM/docs?q=HIDDEN",
        None,
        200,
        lambda r, w: not r["items"],
    ),
    "trashed doc": ("GET", "/docs/{trashed_doc}", None, 404, None),
    "doc of trashed project": ("GET", "/docs/{gone_doc}", None, 404, None),
    "events": (
        "GET",
        "/events",
        None,
        200,
        lambda r, w: sorted(e["ticket_key"] for e in r["events"]) == ["NM-1", "NM-3"],
    ),
    "trashed ticket update": (
        "PATCH",
        "/tickets/NM-2",
        {"version": 2, "title": "x"},
        404,
        None,
    ),
    "trashed ticket comment": (
        "POST",
        "/tickets/NM-2/comments",
        {"body": "x"},
        404,
        None,
    ),
    "trashed ticket delete": ("DELETE", "/tickets/NM-2?version=2", None, 404, None),
    "bulk edit names a trashed ticket": (
        "PATCH",
        "/tickets",
        lambda w: {
            "tickets": [{"key": "NM-2", "version": w["trashed"]["version"]}],
            "changes": {"priority": "high"},
        },
        404,
        lambda r, w: r["items"][0]["outcome"] == "not_found",
    ),
    "assign to a trashed arc": (
        "PATCH",
        "/tickets/NM-1",
        lambda w: {"version": w["live"]["version"], "arc_id": w["trashed_arc"]["id"]},
        404,
        None,
    ),
    "create in a trashed arc": (
        "POST",
        "/projects/NM/tickets",
        lambda w: {"title": "x", "arc_id": w["trashed_arc"]["id"]},
        404,
        None,
    ),
    "trashed arc update": (
        "PATCH",
        "/arcs/{trashed_arc}",
        {"version": 1, "title": "x"},
        404,
        None,
    ),
    "trashed doc update": (
        "PATCH",
        "/docs/{trashed_doc}",
        lambda w: {"updated_at": w["trashed_doc"]["updated_at"], "title": "x"},
        404,
        None,
    ),
}


@pytest.mark.parametrize("case", PATHS.values(), ids=PATHS)
def test_trashed_rows_are_hidden_from_every_active_path(client, world, case):
    method, path, body, status, check = case
    path = path.format(
        trashed_arc=world["trashed_arc"]["id"],
        gone_arc=world["gone_arc"]["id"],
        arc=world["arc"]["id"],
        trashed=world["trashed"]["id"],
        trashed_doc=world["trashed_doc"]["id"],
        gone_doc=world["gone_doc"]["id"],
        view_query=world["view"]["query"],
    )
    json = body(world) if callable(body) else body
    response = client.request(method, f"{API}{path}", json=json)
    assert response.status_code == status, response.text
    if status == 200:
        assert "HIDDEN" not in response.text
        assert not any(i in response.text for i in world["hidden_ids"])
    if check is not None:
        assert check(response.json(), world), response.text


def schema(database):
    with closing(sqlite3.connect(database)) as db:
        return db.execute(
            "SELECT type, name, sql FROM sqlite_schema ORDER BY type, name"
        ).fetchall()


def test_migration_rerun_on_an_expanded_database_changes_nothing(client, database):
    make(client, "/projects", key="NM", name="Machine")
    make(client, "/projects/NM/tickets", title="Kept")
    before = schema(database)
    storage.initialize()
    assert schema(database) == before
    with closing(sqlite3.connect(database)) as db:
        for table, added in storage._TRASH_COLUMNS.items():
            names = [row[1] for row in db.execute(f"PRAGMA table_xinfo({table})")]
            assert names[-len(added) :] == list(added), table
            assert all(names.count(column) == 1 for column in added), table
        assert db.execute("SELECT title, deleted_at FROM tickets").fetchall() == [
            ("Kept", None)
        ]


def test_deletes_stay_hard_deletes_and_create_no_trash(client, database):
    make(client, "/projects", key="NM", name="Machine")
    arc = make(client, "/projects/NM/arcs", title="Arc")
    make(client, "/projects/NM/tickets", title="Assigned", arc_id=arc["id"])
    gone = make(client, "/projects/NM/tickets", title="Gone")
    doc = make(client, "/projects/NM/docs", title="Doc")
    ok(client.delete(f"{API}/tickets/NM-2", params={"version": gone["version"]}), 204)
    ok(
        client.delete(
            f"{API}/docs/{doc['id']}", params={"updated_at": doc["updated_at"]}
        ),
        204,
    )
    ok(client.delete(f"{API}/arcs/{arc['id']}", params={"version": 1}), 204)
    with closing(sqlite3.connect(database)) as db:
        assert (
            db.execute("SELECT id FROM docs UNION ALL SELECT id FROM arcs").fetchall()
            == []
        )
        assert db.execute(
            "SELECT number, arc_id, deleted_at, trash_batch_id FROM tickets"
        ).fetchall() == [(1, None, None, None)]
    version = ok(client.get(f"{API}/projects/NM"))["version"]
    ok(client.delete(f"{API}/projects/NM", params={"version": version}), 204)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT count(1) FROM tickets").fetchone() == (0,)
        assert db.execute(
            "SELECT deleted_at IS NOT NULL, trash_batch_id FROM projects"
        ).fetchall() == [(1, None)]
        assert db.execute("SELECT count(1) FROM task_trash_batches").fetchone() == (0,)
