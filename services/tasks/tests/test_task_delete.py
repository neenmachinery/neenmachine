"""DELETE moves a project, arc, ticket, or doc to Trash: one authored batch that restore brings back."""

import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from nm_svc_activity import neenmachine
from nm_svc_tasks.app import app

API = "/tasks/api"
ADA = {"X-Neenmachine-Author": "Ada", "Tailscale-User-Login": "ada"}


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
    return response.json()


def make(client, path, **body):
    return ok(client.post(f"{API}{path}", json=body), 201)


def delete(client, path, **precondition):
    return ok(client.delete(f"{API}{path}", params=precondition, headers=ADA))


def restore(client, batch, status=200):
    return ok(client.post(f"{API}/trash/{batch['id']}/restore"), status)


def keys(client, **query):
    return [t["key"] for t in ok(client.get(f"{API}/tickets", params=query))["items"]]


@pytest.fixture
def nm(client):
    """NM: an arc with NM-1, NM-2 unassigned, NM-3 done, and a doc."""
    project = make(client, "/projects", key="NM", name="Machine")
    arc = make(client, "/projects/NM/arcs", title="Arc")
    make(client, "/projects/NM/tickets", title="First", arc_id=arc["id"])
    make(client, "/projects/NM/tickets", title="Second")
    make(client, "/projects/NM/tickets", title="Old", status="done")
    doc = make(client, "/projects/NM/docs", title="Doc")
    return {"project": project, "arc": arc, "doc": doc}


def queues(client):
    return {
        "active": keys(client, view="active"),
        "history": keys(client, view="history"),
        "all": keys(client),
    }


@pytest.mark.parametrize("kind", ["ticket", "doc", "arc", "project"])
def test_delete_returns_one_authored_batch_and_restore_round_trips(
    client, database, nm, kind
):
    path, precondition, read = {
        "ticket": ("/tickets/NM-2", {"version": 1}, "/tickets/NM-2"),
        "doc": (
            f"/docs/{nm['doc']['id']}",
            {"updated_at": nm["doc"]["updated_at"]},
            f"/docs/{nm['doc']['id']}",
        ),
        "arc": (f"/arcs/{nm['arc']['id']}", {"version": 1}, f"/arcs/{nm['arc']['id']}"),
        "project": ("/projects/NM", {"version": 1}, "/projects/NM"),
    }[kind]
    before = ok(client.get(f"{API}{read}"))
    entry = delete(client, path, **precondition)
    assert entry["root_type"] == kind and entry["root_id"] == before["id"]
    assert entry["deleted_by"] == {"name": "Ada", "login": "ada"}
    assert ok(client.get(f"{API}/trash"))["items"] == [entry]
    assert ok(client.get(f"{API}{read}"), 404)["code"] == f"{kind}_not_found"
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT count(1) FROM task_trash_batches").fetchone() == (1,)

    restored = restore(client, entry)
    assert (restored["root_type"], restored["id"]) == (kind, before["id"])
    assert ok(client.get(f"{API}{read}")) == before
    assert ok(client.get(f"{API}/trash"))["items"] == []


def test_ticket_and_doc_leave_their_active_views_until_restore(client, nm):
    before = queues(client)
    ticket = delete(client, "/tickets/NM-2", version=1)
    assert all("NM-2" not in rows for rows in queues(client).values())
    doc = delete(client, f"/docs/{nm['doc']['id']}", updated_at=nm["doc"]["updated_at"])
    assert ok(client.get(f"{API}/projects/NM/docs"))["items"] == []
    assert ok(client.get(f"{API}/projects/NM"))["doc_count"] == 0
    restore(client, ticket)
    restore(client, doc)
    assert queues(client) == before
    assert [d["id"] for d in ok(client.get(f"{API}/projects/NM/docs"))["items"]] == [
        nm["doc"]["id"]
    ]


def test_arc_delete_unassigns_its_tickets_and_restore_reconnects_them(client, nm):
    arc = nm["arc"]["id"]
    entry = delete(client, f"/arcs/{arc}", version=1)
    assert entry["counts"] == {"arcs": 1, "tickets": 0, "docs": 0}
    assert ok(client.get(f"{API}/tickets/NM-1"))["arc"] is None
    assert keys(client, project="NM", arc="none") == ["NM-2", "NM-1", "NM-3"]
    assert ok(client.get(f"{API}/projects/NM/arcs"))["items"] == []
    restore(client, entry)
    assert ok(client.get(f"{API}/tickets/NM-1"))["arc"]["id"] == arc
    assert keys(client, project="NM", arc=arc) == ["NM-1"]


def test_project_delete_takes_its_rows_out_of_every_queue_and_restore_returns_them(
    client, nm
):
    before = queues(client)
    entry = delete(client, "/projects/NM", version=1)
    assert entry["counts"] == {"arcs": 1, "tickets": 3, "docs": 1}
    assert queues(client) == {"active": [], "history": [], "all": []}
    assert ok(client.get(f"{API}/tickets", params={"project": "NM"}), 404)
    assert ok(client.get(f"{API}/projects", params={"archived": "all"}))["items"] == []
    restore(client, entry)
    assert queues(client) == before
    assert ok(client.get(f"{API}/projects/NM"))["ticket_count"] == 3


def test_activity_reports_the_project_moved_to_trash(client, nm):
    delete(client, "/projects/NM", version=1)
    page = ok(client.get(f"{API}/events"))
    added = page["events"][-1]
    assert (added["kind"], added["title"], added["author"]["name"]) == (
        "project_deleted",
        "moved project NM to trash",
        "Ada",
    )
    activity, _ = neenmachine._task_page(page, "/tasks", 0)
    assert activity[-1].kind == "project_deleted"
    assert "moved project NM to trash" in activity[-1].title


def test_a_duplicate_delete_finds_nothing_and_makes_no_second_batch(client, nm):
    delete(client, "/tickets/NM-2", version=1)
    again = client.delete(f"{API}/tickets/NM-2", params={"version": 1})
    assert ok(again, 404)["code"] == "ticket_not_found"
    delete(client, "/projects/NM", version=1)
    again = client.delete(f"{API}/projects/NM", params={"version": 1})
    assert ok(again, 404)["code"] == "project_not_found"
    assert len(ok(client.get(f"{API}/trash"))["items"]) == 2


def test_restore_conflicts_are_refused_without_partial_rows(client, database, nm):
    before = keys(client)
    ticket = delete(client, "/tickets/NM-2", version=1)
    project = delete(client, "/projects/NM", version=1)
    refused = restore(client, ticket, 409)
    assert refused["code"] == "project_in_trash"
    taken = client.post(f"{API}/projects", json={"key": "NM", "name": "again"})
    assert ok(taken, 409)["code"] == "project_key_in_trash"
    restore(client, project)
    assert "NM-2" not in keys(client)  # trashed before the project: its own batch
    assert restore(client, project, 404)["code"] == "trash_batch_not_found"
    restore(client, ticket)
    assert keys(client) == before


def test_old_feed_delete_rows_from_a_rollback_revision_still_read(client, database, nm):
    """A rolled-back revision deletes hard and writes op 'delete'; the feed still serves it."""
    after = ok(client.get(f"{API}/changes"))["next_cursor"]
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "INSERT INTO task_changes(entity_type, entity_id, project_id, op, version, occurred_at)"
            " VALUES ('ticket', 'x', ?, 'delete', NULL, '2026-12-06T00:00:00.000000Z')",
            (nm["project"]["id"],),
        )
    (row,) = ok(client.get(f"{API}/changes", params={"after": after}))["items"]
    assert (row["entity_type"], row["op"], row["version"]) == ("ticket", "delete", None)
