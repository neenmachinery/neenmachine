"""Task trash batches: ownership, restore, purge order, and the dormant purge job."""

import sqlite3
import tomllib
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from nm_svc_activity import neenmachine
from nm_svc_tasks import storage
from nm_svc_tasks.app import app

API = "/tasks/api"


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


def trash(client, path, **precondition):
    return ok(client.post(f"{API}{path}/trash", params=precondition))


def rows(database, sql, *params):
    with closing(sqlite3.connect(database)) as db:
        return db.execute(sql, params).fetchall()


def batches(database, table):
    return dict(rows(database, f"SELECT id, trash_batch_id FROM {table}"))


def changes(database, after=0):
    return rows(
        database,
        "SELECT entity_type, op FROM task_changes WHERE id > ? ORDER BY id",
        after,
    )


def high_water(database):
    return rows(database, "SELECT coalesce(max(id), 0) FROM task_changes")[0][0]


@pytest.fixture
def project(client):
    """NM with one arc, two tickets (one in the arc), and a doc."""
    nm = make(client, "/projects", key="NM", name="Machine")
    arc = make(client, "/projects/NM/arcs", title="Arc")
    first = make(client, "/projects/NM/tickets", title="First", arc_id=arc["id"])
    second = make(client, "/projects/NM/tickets", title="Second")
    doc = make(client, "/projects/NM/docs", title="Doc")
    return {"nm": nm, "arc": arc, "first": first, "second": second, "doc": doc}


def test_nested_batches_keep_ownership_through_project_restore(
    client, database, project
):
    child = trash(client, "/tickets/NM-2", version=1)
    assert child["key"] == "NM-2" and child["counts"]["tickets"] == 1
    whole = trash(client, "/projects/NM", version=project["nm"]["version"])
    assert whole["counts"] == {"arcs": 1, "tickets": 1, "docs": 1}
    assert batches(database, "tickets") == {
        project["first"]["id"]: whole["id"],
        project["second"]["id"]: child["id"],
    }
    listed = ok(client.get(f"{API}/trash"))["items"]
    assert [(i["root_type"], i["id"]) for i in listed] == [
        ("project", whole["id"]),
        ("ticket", child["id"]),
    ]
    assert "purges" not in str(listed)

    after = high_water(database)
    restored = ok(client.post(f"{API}/trash/{whole['id']}/restore"))
    assert restored == {
        "root_type": "project",
        "id": project["nm"]["id"],
        "key": "NM",
        "title": "Machine",
        "project": {"id": project["nm"]["id"], "key": "NM", "name": "Machine"},
    }
    assert sorted(changes(database, after)) == sorted(
        [("ticket", "restore"), ("doc", "restore"), ("arc", "restore")]
        + [("project", "restore")]
    )
    assert batches(database, "tickets")[project["second"]["id"]] == child["id"]
    assert [t["key"] for t in ok(client.get(f"{API}/tickets"))["items"]] == ["NM-1"]
    assert [i["id"] for i in ok(client.get(f"{API}/trash"))["items"]] == [child["id"]]
    ok(client.get(f"{API}/tickets/NM-2"), 404)


def test_child_restore_waits_for_its_trashed_project(client, project):
    child = trash(
        client,
        "/docs/" + project["doc"]["id"],
        updated_at=project["doc"]["updated_at"],
    )
    trash(client, "/projects/NM", version=project["nm"]["version"])
    refused = ok(client.post(f"{API}/trash/{child['id']}/restore"), 409)
    assert refused["code"] == "project_in_trash"


def test_child_batch_purges_before_its_parent_and_purge_deletes_history(
    client, database, project
):
    trash(client, "/tickets/NM-2", version=1)
    whole = trash(client, "/projects/NM", version=project["nm"]["version"])
    refused = ok(client.delete(f"{API}/trash/{whole['id']}"), 409)
    assert refused["code"] == "trash_conflict"

    now = datetime.now(UTC)
    assert storage.purge_trash(now) == {"purged": 0, "skipped": 0, "failed": 0}
    later = now + timedelta(days=31)
    assert storage.purge_trash(later) == {"purged": 2, "skipped": 0, "failed": 0}
    assert rows(database, "SELECT count(1) FROM task_trash_batches") == [(0,)]
    for table in ("tickets", "arcs", "docs", "comments", "ticket_labels", "events"):
        assert rows(database, f"SELECT count(1) FROM {table}") == [(0,)], table
    # A purged project is a retired key, exactly like a hard-deleted one.
    assert rows(database, "SELECT key, trash_batch_id FROM projects") == [("NM", None)]
    retired = ok(client.post(f"{API}/projects", json={"key": "NM", "name": "x"}), 409)
    assert retired["code"] == "retired_project_key"


def test_purge_of_a_ticket_keeps_other_history(client, database, project):
    make(client, "/tickets/NM-1/comments", body="note")
    ticket = trash(client, "/tickets/NM-1", version=2)
    after = high_water(database)
    ok(client.delete(f"{API}/trash/{ticket['id']}"), 204)
    assert changes(database, after) == [("ticket", "purge")]
    assert rows(database, "SELECT ticket_key FROM events ORDER BY id") == [("NM-2",)]
    assert rows(database, "SELECT count(1) FROM comments") == [(0,)]
    ok(client.delete(f"{API}/trash/{ticket['id']}"), 404)


def test_project_trash_adds_one_event_and_keeps_the_rest_until_purge(client, project):
    def events():
        return ok(client.get(f"{API}/events"))

    before = events()["events"]
    assert [e["ticket_key"] for e in before] == ["NM-1", "NM-2"]
    whole = ok(
        client.post(
            f"{API}/projects/NM/trash",
            params={"version": project["nm"]["version"]},
            headers={"X-Neenmachine-Author": "Ada"},
        )
    )
    page = events()
    added = page["events"][-1]
    assert page["events"][:-1] == before
    assert (added["kind"], added["title"], added["author"]["name"]) == (
        "project_deleted",
        "moved project NM to trash",
        "Ada",
    )
    activity, _ = neenmachine._task_page(page, "/tasks", 0)
    assert activity[-1].kind == "project_deleted"
    ok(client.post(f"{API}/trash/{whole['id']}/restore"))
    assert events()["events"] == page["events"]
    whole = trash(client, "/projects/NM", version=project["nm"]["version"])
    ok(client.delete(f"{API}/trash/{whole['id']}"), 204)
    assert events()["events"] == []


def test_restore_is_atomic(client, database, project):
    whole = trash(client, "/projects/NM", version=project["nm"]["version"])
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            """CREATE TRIGGER fail_last_write BEFORE DELETE ON task_trash_batches
                BEGIN SELECT RAISE(ABORT, 'injected'); END"""
        )
    with closing(sqlite3.connect(database)) as db:
        before = list(db.iterdump())
    with pytest.raises(sqlite3.IntegrityError, match="injected"):
        storage.restore_trash(whole["id"])
    with closing(sqlite3.connect(database)) as db:
        assert list(db.iterdump()) == before


def test_duplicate_titles_restore_unchanged(client, database, project):
    twin_arc = make(client, "/projects/NM/arcs", title="Arc")
    make(client, "/projects/NM/tickets", title="Second")
    twin_doc = make(client, "/projects/NM/docs", title="Doc")
    trashed = [
        trash(client, f"/arcs/{project['arc']['id']}", version=1),
        trash(client, "/tickets/NM-2", version=1),
        trash(
            client,
            f"/docs/{project['doc']['id']}",
            updated_at=project["doc"]["updated_at"],
        ),
    ]
    assert [t["title"] for t in ok(client.get(f"{API}/trash?q=ARC"))["items"]] == [
        "Arc"
    ]
    for entry in trashed:
        restored = ok(client.post(f"{API}/trash/{entry['id']}/restore"))
        assert (restored["id"], restored["title"]) == (entry["root_id"], entry["title"])
    assert sorted(
        a["title"] for a in ok(client.get(f"{API}/projects/NM/arcs"))["items"]
    ) == [
        "Arc",
        "Arc",
    ]
    docs = ok(client.get(f"{API}/projects/NM/docs"))["items"]
    assert sorted(d["id"] for d in docs) == sorted(
        [project["doc"]["id"], twin_doc["id"]]
    )
    assert [t["title"] for t in ok(client.get(f"{API}/tickets?q=Second"))["items"]] == [
        "Second",
        "Second",
    ]
    assert twin_arc["id"] != project["arc"]["id"]


def test_project_key_stays_reserved_in_trash(client, project):
    whole = trash(client, "/projects/NM", version=project["nm"]["version"])
    taken = ok(client.post(f"{API}/projects", json={"key": "NM", "name": "x"}), 409)
    assert taken["code"] == "project_key_in_trash"
    assert ok(client.post(f"{API}/trash/{whole['id']}/restore"))["key"] == "NM"
    assert ok(client.get(f"{API}/projects/NM"))["name"] == "Machine"


def test_arc_trash_unassigns_its_tickets_until_restore(client, database, project):
    after = high_water(database)
    arc = trash(client, f"/arcs/{project['arc']['id']}", version=1)
    assert changes(database, after) == [("arc", "trash")]
    assert batches(database, "tickets") == {
        project["first"]["id"]: None,
        project["second"]["id"]: None,
    }
    assert ok(client.get(f"{API}/tickets/NM-1"))["arc"] is None
    after = high_water(database)
    ok(client.post(f"{API}/trash/{arc['id']}/restore"))
    assert changes(database, after) == [("arc", "restore")]
    assert ok(client.get(f"{API}/tickets/NM-1"))["arc"]["id"] == project["arc"]["id"]


def test_trash_lists_who_deleted_it(client, database, project):
    trash(client, "/tickets/NM-1", version=1)
    ok(
        client.post(
            f"{API}/tickets/NM-2/trash",
            params={"version": 1},
            headers={"X-Neenmachine-Author": "Ada", "Tailscale-User-Login": "ada"},
        )
    )
    with closing(sqlite3.connect(database)) as db, db:  # a batch made before authors
        db.execute(
            "UPDATE task_trash_batches SET deleted_by = NULL, deleted_login = NULL"
            " WHERE root_id = ?",
            (project["first"]["id"],),
        )
    listed = ok(client.get(f"{API}/trash"))["items"]
    assert {e["key"]: e["deleted_by"] for e in listed} == {
        "NM-1": None,
        "NM-2": {"name": "Ada", "login": "ada"},
    }


def test_trash_checks_the_precondition_and_hides_trashed_targets(client, project):
    assert (
        ok(client.post(f"{API}/tickets/NM-1/trash", params={"version": 9}), 409)["code"]
        == "stale_update"
    )
    trash(client, "/tickets/NM-1", version=1)
    ok(client.post(f"{API}/tickets/NM-1/trash", params={"version": 1}), 404)
    ok(client.post(f"{API}/trash/{'0' * 32}/restore"), 404)


def test_hard_project_delete_takes_its_child_batches(client, database, project):
    trash(client, "/tickets/NM-2", version=1)
    ok(
        client.delete(
            f"{API}/projects/NM", params={"version": project["nm"]["version"]}
        ),
        204,
    )
    assert rows(database, "SELECT count(1) FROM task_trash_batches") == [(0,)]
    assert ok(client.get(f"{API}/trash"))["items"] == []


def test_purge_skips_a_batch_restored_after_its_read(
    client, monkeypatch, caplog, project
):
    trash(client, "/tickets/NM-2", version=1)
    purge = storage.purge_trash_batch

    def restored_first(batch_id):
        storage.restore_trash(batch_id)
        purge(batch_id)

    monkeypatch.setattr(storage, "purge_trash_batch", restored_first)
    later = datetime.now(UTC) + timedelta(days=31)
    assert storage.purge_trash(later) == {"purged": 0, "skipped": 1, "failed": 0}
    assert not [r for r in caplog.records if r.levelname == "ERROR"]
    ok(client.get(f"{API}/tickets/NM-2"))


def test_purge_is_not_scheduled():
    manifest = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "service.toml").read_text()
    )
    assert "purge_trash" not in str(manifest.get("schedule"))
