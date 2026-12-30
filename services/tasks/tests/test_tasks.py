import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event, Lock

import nm_core.db
import pytest
from fastapi.testclient import TestClient
from nm_svc_tasks import storage
from nm_svc_tasks.app import app
from nm_svc_tasks.model import (
    Author,
    DocCreate,
    TaskError,
    TicketBulkEdit,
    TicketCreate,
    TicketPatch,
)

API = "/tasks/api"
PROJECT = f"{API}/projects/NM"
TICKETS = f"{API}/tickets"
TICKET = f"{TICKETS}/NM-1"
EVENTS = f"{API}/events"
LOCAL = Author("local")


@pytest.fixture
def database(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("NM_ALLOWED_LOGINS", raising=False)
    return tmp_path / "tasks" / "tasks.db"


@pytest.fixture
def client(database):
    with TestClient(app) as client:
        yield client


def result(response, status=200):
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "no-store"
    if status == 204:
        assert response.content == b""
        return None
    return response.json()


def create_project(client, key="NM", **fields):
    return result(
        client.post(f"{API}/projects", json={"key": key, "name": "Machine", **fields}),
        201,
    )


def create_ticket(client, **fields):
    return result(
        client.post(f"{PROJECT}/tickets", json={"title": "Ship tracker", **fields}), 201
    )


def create_doc(client, **fields):
    return result(
        client.post(f"{PROJECT}/docs", json={"title": "Architecture", **fields}), 201
    )


def create_arc(client, project="NM", **fields):
    return result(
        client.post(
            f"{API}/projects/{project}/arcs",
            json={"title": "Host Achilles", **fields},
        ),
        201,
    )


def test_arc_migration_preserves_existing_tickets_and_is_idempotent(database):
    database.parent.mkdir(parents=True)
    audit = """created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        created_by TEXT NOT NULL, created_login TEXT, updated_by TEXT NOT NULL,
        updated_login TEXT"""
    with closing(sqlite3.connect(database)) as db:
        db.executescript(
            f"""
            CREATE TABLE projects (
                id TEXT PRIMARY KEY, key TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '', next_ticket_number INTEGER NOT NULL DEFAULT 1,
                version INTEGER NOT NULL DEFAULT 1, archived_at TEXT, deleted_at TEXT, {audit}
            );
            CREATE TABLE tickets (
                id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
                number INTEGER NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'backlog', priority TEXT NOT NULL DEFAULT 'none',
                version INTEGER NOT NULL DEFAULT 1, {audit}, UNIQUE(project_id, number)
            );
            """
        )
        values = ("2026-01-01T00:00:00.000000Z", "local", None)
        db.execute(
            """INSERT INTO projects(id,key,name,created_at,updated_at,created_by,created_login,updated_by,updated_login)
                VALUES ('p','NM','Machine',?,?,?,?,?,?)""",
            (values[0], values[0], values[1], values[2], values[1], values[2]),
        )
        db.execute(
            """INSERT INTO tickets(id,project_id,number,title,created_at,updated_at,created_by,created_login,updated_by,updated_login)
                VALUES ('t','p',1,'Existing',?,?,?,?,?,?)""",
            (values[0], values[0], values[1], values[2], values[1], values[2]),
        )
        db.commit()
    storage.initialize()
    storage.initialize()
    with closing(sqlite3.connect(database)) as db:
        assert [row[1] for row in db.execute("PRAGMA table_info(tickets)")].count(
            "arc_id"
        ) == 1
        assert db.execute("SELECT arc_id FROM tickets WHERE id = 't'").fetchone() == (
            None,
        )


def test_arc_crud_assignment_progress_filters_and_lifecycle(client, database):
    project = create_project(client)
    planned = create_arc(client, description="Straße plan")
    active = create_arc(client, title="Active", status="active")
    done = create_arc(client, title="Done", status="done")
    canceled = create_arc(client, title="Canceled", status="canceled")
    assert re.fullmatch(r"[0-9a-f]{32}", planned["id"])
    assert planned["project"]["key"] == "NM"
    assert planned["progress"] == {"done": 0, "total": 0}
    assert planned["version"] == 1
    listed = result(client.get(f"{PROJECT}/arcs"))["items"]
    assert [arc["id"] for arc in listed] == [
        planned["id"],
        active["id"],
        done["id"],
        canceled["id"],
    ]
    assert result(client.get(f"{PROJECT}/arcs", params={"q": "STRASSE"}))["items"] == [
        planned
    ]
    assert (
        result(client.get(f"{PROJECT}/arcs", params={"status": "active,done"}))["total"]
        == 2
    )
    assert result(client.get(f"{API}/arcs/{planned['id']}")) == planned

    edited = result(
        client.patch(
            f"{API}/arcs/{planned['id']}",
            json={"version": 1, "title": "Hosting Achilles", "status": "active"},
        )
    )
    assert edited["version"] == 2 and edited["updated_at"] > planned["updated_at"]
    stale = result(
        client.patch(
            f"{API}/arcs/{planned['id']}", json={"version": 1, "status": "done"}
        ),
        409,
    )
    assert stale["code"] == "stale_update" and stale["current"] == edited

    ticket = create_ticket(client, arc_id=planned["id"], status="todo")
    assert ticket["arc"] == {
        "id": planned["id"],
        "title": "Hosting Achilles",
        "status": "active",
    }
    assert result(client.get(f"{API}/arcs/{planned['id']}"))["progress"] == {
        "done": 0,
        "total": 1,
    }
    ticket = result(client.patch(TICKET, json={"version": 1, "status": "done"}))
    assert result(client.get(f"{API}/arcs/{planned['id']}"))["progress"] == {
        "done": 1,
        "total": 1,
    }
    ticket = result(client.patch(TICKET, json={"version": 2, "status": "canceled"}))
    assert result(client.get(f"{API}/arcs/{planned['id']}"))["progress"] == {
        "done": 0,
        "total": 0,
    }
    assert len(result(client.get(TICKETS, params={"arc": planned["id"]}))["items"]) == 1
    assert len(result(client.get(TICKETS, params={"arc": "none"}))["items"]) == 0
    ticket = result(client.patch(TICKET, json={"version": 3, "arc_id": None}))
    assert ticket["arc"] is None
    assert len(result(client.get(TICKETS, params={"arc": "none"}))["items"]) == 1
    ticket = result(client.patch(TICKET, json={"version": 4, "arc_id": active["id"]}))
    assert len(result(client.get(TICKETS, params={"arc": planned["id"]}))["items"]) == 0
    assert len(result(client.get(TICKETS, params={"arc": active["id"]}))["items"]) == 1
    ticket = result(client.patch(TICKET, json={"version": 5, "arc_id": planned["id"]}))

    stale_delete = result(
        client.delete(f"{API}/arcs/{planned['id']}", params={"version": 1}), 409
    )
    assert stale_delete["current"]["version"] == 2
    assert result(client.get(TICKET))["arc"]["id"] == planned["id"]
    result(client.delete(f"{API}/arcs/{planned['id']}", params={"version": 2}), 200)
    kept = result(client.get(TICKET))
    assert kept["id"] == ticket["id"] and kept["arc"] is None
    assert result(client.get(PROJECT))["arc_count"] == 3
    temporary = create_ticket(client, arc_id=active["id"], status="todo")
    assert result(client.get(f"{API}/arcs/{active['id']}"))["progress"]["total"] == 1
    result(
        client.delete(
            f"{TICKETS}/{temporary['key']}", params={"version": temporary["version"]}
        ),
        200,
    )
    assert result(client.get(f"{API}/arcs/{active['id']}"))["progress"]["total"] == 0

    archived = result(
        client.patch(PROJECT, json={"version": project["version"], "archived": True})
    )
    assert result(client.get(f"{PROJECT}/arcs"))["total"] == 3
    assert len(result(client.get(TICKETS))["items"]) == 0
    before = result(client.get(EVENTS))["next_after"]
    result(client.delete(PROJECT, params={"version": archived["version"]}), 200)
    assert (
        result(client.get(EVENTS, params={"after": before}))["events"][0]["kind"]
        == "project_deleted"
    )
    with closing(sqlite3.connect(database)) as db:
        assert db.execute(
            "SELECT count(1) FROM arcs WHERE deleted_at IS NULL"
        ).fetchone() == (0,)


def test_arc_cross_project_errors_and_delete_clears_all_assignments(client):
    create_project(client)
    create_project(client, key="ZZ")
    arc = create_arc(client)
    other = create_arc(client, project="ZZ")
    missing = "0" * 32
    assert (
        result(
            client.post(f"{PROJECT}/tickets", json={"title": "x", "arc_id": missing}),
            404,
        )["code"]
        == "arc_not_found"
    )
    mismatch = result(
        client.post(f"{PROJECT}/tickets", json={"title": "x", "arc_id": other["id"]}),
        422,
    )
    assert mismatch == {
        "code": "arc_project_mismatch",
        "detail": f"arc {other['id']} does not belong to project NM.",
    }
    assert (
        result(client.get(TICKETS, params={"project": "NM", "arc": other["id"]}), 422)[
            "code"
        ]
        == "arc_project_mismatch"
    )
    assert (
        result(client.get(TICKETS, params={"arc": "BAD"}), 422)["code"]
        == "invalid_request"
    )
    assert (
        result(
            client.post(f"{PROJECT}/tickets", json={"title": "x", "arc_id": "BAD"}), 422
        )["code"]
        == "invalid_request"
    )
    first = create_ticket(client, arc_id=arc["id"])
    second = create_ticket(client, arc_id=arc["id"])
    result(client.delete(f"{API}/arcs/{arc['id']}", params={"version": 1}), 200)
    assert result(client.get(f"{TICKETS}/{first['key']}"))["arc"] is None
    assert result(client.get(f"{TICKETS}/{second['key']}"))["arc"] is None


def test_project_crud_archive_search_counts_and_retired_key(client, database):
    assert result(client.get("/tasks/healthz")) == {"status": "ok"}
    project = create_project(client, name=" Machine ", description="Straße 100%")
    assert re.fullmatch(r"[0-9a-f]{32}", project["id"])
    assert re.fullmatch(r".*\.\d{6}Z", project["created_at"])
    assert project["created_at"] == project["updated_at"]
    assert project["name"] == "Machine" and project["version"] == 1
    assert "next_ticket_number" not in project
    assert result(client.get(f"{API}/projects/nm")) == project
    duplicate = result(
        client.post(f"{API}/projects", json={"key": "NM", "name": "again"}), 409
    )
    assert duplicate["code"] == "duplicate_project_key" and duplicate["current"] is None
    immutable = result(client.patch(PROJECT, json={"version": 1, "key": "XX"}), 422)
    assert immutable == {
        "code": "invalid_request",
        "detail": "body: Value error, project key cannot be changed; create a new project if a different key is required.",
    }

    create_ticket(client, status="canceled")
    open_ticket = create_ticket(
        client, status="todo", labels=["bug"], links=[{"url": "/artifacts"}]
    )
    result(
        client.post(
            f"{TICKETS}/{open_ticket['key']}/comments",
            json={"body": "keep until delete"},
        ),
        201,
    )
    doc = create_doc(client)
    current = result(client.get(PROJECT))
    assert (
        current["ticket_count"],
        current["open_ticket_count"],
        current["doc_count"],
    ) == (2, 1, 1)
    assert current["version"] == project["version"]
    assert result(
        client.get(f"{API}/projects", params={"q": "STRASSE 100%", "limit": 1})
    ) == {
        "items": [current],
        "total": 1,
        "limit": 1,
        "offset": 0,
    }
    assert result(client.get(f"{API}/projects", params={"q": "%missing"}))["total"] == 0
    stale = result(client.patch(PROJECT, json={"version": 7, "name": "lost"}), 409)
    assert stale["code"] == "stale_update" and stale["current"] == current

    archived = result(
        client.patch(PROJECT, json={"version": 1, "archived": True, "name": "Renamed"})
    )
    assert archived["archived"] and archived["version"] == 2
    assert archived["updated_at"] > project["updated_at"]
    assert archived["created_at"] == project["created_at"]
    assert result(client.get(f"{API}/projects"))["total"] == 0
    for flag in ("true", "all"):
        assert result(client.get(f"{API}/projects", params={"archived": flag}))[
            "items"
        ] == [archived]
    assert len(result(client.get(TICKETS))["items"]) == 0
    assert len(result(client.get(TICKETS, params={"project": "nm"}))["items"]) == 2
    assert result(client.get(TICKET))["project"]["name"] == "Renamed"
    assert result(client.get(f"{PROJECT}/docs"))["items"][0]["id"] == doc["id"]

    restored = result(client.patch(PROJECT, json={"version": 2, "archived": False}))
    assert not restored["archived"] and restored["version"] == 3
    stale = result(client.delete(PROJECT, params={"version": 2}), 409)
    assert stale["code"] == "stale_update" and stale["current"] == restored
    feed = result(client.get(EVENTS))
    batch = result(client.delete(PROJECT, params={"version": 3}))
    deleted = result(client.get(EVENTS, params={"after": feed["next_after"]}))
    (event,) = deleted["events"]
    assert event == {
        "id": feed["next_after"] + 1,
        "kind": "project_deleted",
        "ticket_key": None,
        "title": "moved project NM to trash",
        "url": "/tasks?view=projects&q=NM",
        "project_key": "NM",
        "author": {"name": "local", "login": None},
        "occurred_at": event["occurred_at"],
        "before_status": None,
        "after_status": None,
    }
    assert (
        result(client.get(EVENTS))["events"][-1] == event
    )  # history stays until purge
    for path, code in (
        (PROJECT, "project"),
        (TICKET, "ticket"),
        (f"{API}/docs/{doc['id']}", "doc"),
    ):
        assert result(client.get(path), 404)["code"] == f"{code}_not_found"
    assert (
        result(client.delete(PROJECT, params={"version": 3}), 404)["code"]
        == "project_not_found"
    )
    assert (
        result(client.get(f"{API}/projects", params={"archived": "all"}))["total"] == 0
    )
    result(client.delete(f"{API}/trash/{batch['id']}"), 204)  # purge retires the key
    assert result(client.get(EVENTS))["events"] == []
    retired = result(
        client.post(f"{API}/projects", json={"key": "NM", "name": "again"}), 409
    )
    assert retired == {
        "code": "retired_project_key",
        "detail": "project key NM was deleted and cannot be reused.",
        "current": None,
    }
    with closing(sqlite3.connect(database)) as db:
        for table in ("tickets", "docs", "comments", "ticket_labels", "ticket_links"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)


def test_ticket_edit_comment_stale_delete_and_number_not_reused(client, database):
    create_project(client)
    ticket = create_ticket(
        client,
        title=" Ship tracker ",
        body="  Markdown\n",
        labels=[" bug "],
        links=[{"url": "/artifacts/"}],
    )
    assert ticket["key"] == "NM-1" and ticket["version"] == 1
    assert ticket["body"] == "  Markdown\n" and ticket["title"] == "Ship tracker"
    assert ticket["labels"] == ["bug"] and ticket["links"] == [
        {"url": "/artifacts/", "title": ""}
    ]
    assert result(client.get(TICKET)) == ticket
    edit = result(
        client.patch(
            TICKET,
            json={
                "version": 1,
                "status": "todo",
                "labels": ["ux"],
                "links": [{"url": "https://example.org/pr", "title": " PR "}],
            },
        )
    )
    assert edit["version"] == 2 and edit["updated_at"] > ticket["updated_at"]
    assert edit["created_at"] == ticket["created_at"] and edit["status"] == "todo"
    assert edit["labels"] == ["ux"] and edit["links"] == [
        {"url": "https://example.org/pr", "title": "PR"}
    ]
    stale = result(
        client.patch(
            TICKET, json={"version": 1, "status": "done", "labels": [], "links": []}
        ),
        409,
    )
    assert stale["code"] == "stale_update" and stale["current"] == edit
    assert result(client.get(TICKET)) == edit
    event_count = result(client.get(EVENTS))["next_after"]
    edit = result(
        client.patch(TICKET, json={"version": 2, "status": "todo", "priority": "high"})
    )
    assert result(client.get(EVENTS))["next_after"] == event_count

    comments = []
    for body in ("  first\n", "second"):
        posted = result(client.post(f"{TICKET}/comments", json={"body": body}), 201)
        comments.append(posted["comment"])
        assert posted["comment"]["body"] == body
        assert posted["ticket_version"] == edit["version"] + len(comments)
    current = {**edit, "version": posted["ticket_version"], "comment_count": 2}
    stale = result(client.delete(TICKET, params={"version": edit["version"]}), 409)
    assert stale["code"] == "stale_update" and stale["current"] == current
    assert result(
        client.get(f"{TICKET}/comments", params={"limit": 1, "offset": 1})
    ) == {
        "items": comments[1:],
        "total": 2,
        "limit": 1,
        "offset": 1,
    }
    assert result(client.get(f"{TICKET}/comments"))["items"] == comments
    result(client.delete(TICKET, params={"version": current["version"]}), 200)
    assert result(client.get(f"{TICKET}/comments"), 404)["code"] == "ticket_not_found"
    with closing(sqlite3.connect(database)) as db:  # kept in Trash with the ticket
        assert db.execute("SELECT count(*) FROM comments").fetchone() == (2,)
    assert create_ticket(client)["key"] == "NM-2"
    feed = result(client.get(EVENTS))["events"]
    assert [e["kind"] for e in feed] == [
        "ticket_created",
        "ticket_status_changed",
        "ticket_commented",
        "ticket_commented",
        "ticket_created",
    ]
    assert feed[0]["title"] == "created NM-1: Ship tracker"
    assert feed[0]["url"] == "/tasks?view=tickets&project=NM&id=NM-1"
    assert "first" not in feed[2]["title"]


def test_doc_updated_at_precondition_and_search(client):
    create_project(client)
    older = create_doc(client, body="\n text \n")
    newer = create_doc(client, body="another TEXT")
    url = f"{API}/docs/{older['id']}"
    assert result(client.get(url)) == older
    assert result(client.get(f"{PROJECT}/docs", params={"q": "text", "limit": 1})) == {
        "items": [newer],
        "total": 2,
        "limit": 1,
        "offset": 0,
    }
    assert result(
        client.get(
            f"{PROJECT}/docs", params={"q": "architecture", "limit": 1, "offset": 1}
        )
    )["items"] == [older]
    edit = result(
        client.patch(
            url, json={"updated_at": older["updated_at"], "title": " Old now new "}
        )
    )
    assert (
        edit["updated_at"] > older["updated_at"]
        and edit["created_at"] == older["created_at"]
    )
    assert edit["title"] == "Old now new" and edit["body"] == "\n text \n"
    for response in (
        client.patch(url, json={"updated_at": older["updated_at"], "body": "lost"}),
        client.delete(url, params={"updated_at": older["updated_at"]}),
    ):
        stale = result(response, 409)
        assert stale["code"] == "stale_update" and stale["current"] == edit
    result(client.delete(url, params={"updated_at": edit["updated_at"]}), 200)
    assert result(client.get(url), 404)["code"] == "doc_not_found"


def test_ticket_filters_summary_order_and_pagination(client):
    create_project(client)
    specifications = [
        ("todo", "urgent", ["bug", "ux"]),
        ("backlog", "low", ["bug", "ux"]),
        ("backlog", "high", ["bug", "ux"]),
        ("backlog", "high", ["bug", "ux"]),
        ("backlog", "urgent", ["bug"]),
        ("done", "urgent", ["bug", "ux"]),
    ]
    for status, priority, labels in specifications:
        create_ticket(
            client, status=status, priority=priority, labels=labels, body="Cache"
        )
    query = {
        "project": "nm",
        "q": "cAcHe",
        "status": "todo,backlog",
        "priority": "urgent,high,low",
        "label": ["bug", "ux"],
        "limit": 2,
    }
    first = result(client.get(TICKETS, params=query))
    assert first["has_more"] and [t["number"] for t in first["items"]] == [4, 3]
    assert not {"body", "links", "created_by", "updated_by"} & first["items"][0].keys()
    rest = result(client.get(TICKETS, params={**query, "cursor": first["next_cursor"]}))
    assert [t["number"] for t in rest["items"]] == [2, 1]
    assert rest == {"items": rest["items"], "next_cursor": None, "has_more": False}
    assert [
        t["key"] for t in result(client.get(TICKETS, params={"q": "nm-3"}))["items"]
    ] == ["NM-3"]
    assert len(result(client.get(TICKETS, params={"q": "SHIP TRACKER"}))["items"]) == 6


def test_author_precedence_and_shared_guard(client, monkeypatch):
    cases = [
        ({}, {"name": "local", "login": None}),
        (
            {"tailscale-user-login": "operator@example.org"},
            {"name": "operator@example.org", "login": "operator@example.org"},
        ),
        (
            {
                "X-Neenmachine-Author": "  agent  ",
                "tailscale-user-login": "operator@example.org",
            },
            {"name": "agent", "login": "operator@example.org"},
        ),
        (
            [("tailscale-user-login", "one"), ("tailscale-user-login", "two")],
            {"name": "local", "login": None},
        ),
        ({"X-Neenmachine-Author": "claimed"}, {"name": "claimed", "login": None}),
    ]
    for i, (headers, expected) in enumerate(cases):
        project = result(
            client.post(
                f"{API}/projects",
                json={"key": f"P{i}", "name": "identity"},
                headers=headers,
            ),
            201,
        )
        assert project["created_by"] == project["updated_by"] == expected
    for headers in (
        {"X-Neenmachine-Author": " "},
        {"X-Neenmachine-Author": "a\tb"},
        {"X-Neenmachine-Author": "a" * 101},
    ):
        assert (
            result(
                client.post(
                    f"{API}/projects",
                    json={"key": "NM", "name": "invalid"},
                    headers=headers,
                ),
                422,
            )["code"]
            == "invalid_request"
        )
    monkeypatch.setenv("NM_ALLOWED_LOGINS", "operator@example.org")
    for headers, detail in (
        (
            {
                "Origin": "https://other.example.org",
                "X-Neenmachine-Author": "operator@example.org",
            },
            "Cross-origin mutation denied",
        ),
        (
            {
                "tailscale-user-login": "forged@example.org",
                "X-Neenmachine-Author": "operator@example.org",
            },
            "Tailnet login not allowed",
        ),
    ):
        assert result(
            client.post(
                f"{API}/projects", json={"key": "NM", "name": "denied"}, headers=headers
            ),
            403,
        ) == {"detail": detail}
    assert create_project(client)["created_by"] == {"name": "local", "login": None}
    ticket = create_ticket(client)
    headers = {
        "X-Neenmachine-Author": "agent",
        "tailscale-user-login": "operator@example.org",
    }
    content = result(
        client.post(f"{TICKET}/comments", json={"body": "comment"}, headers=headers),
        201,
    )
    expected = {"name": "agent", "login": "operator@example.org"}
    assert content["comment"]["author"] == expected
    assert result(client.get(TICKET))["updated_by"] == ticket["updated_by"]
    assert result(client.get(EVENTS))["events"][-1]["author"] == expected


@pytest.mark.parametrize(
    ("path", "payload", "field"),
    [
        ("/projects", {"key": "nm", "name": "Machine"}, "key"),
        ("/projects", {"key": "NM", "name": " "}, "name"),
        (
            "/projects",
            {"key": "NM", "name": "Machine", "description": "x" * 20_001},
            "description",
        ),
        ("/projects/NM/tickets", {"title": "x", "status": "open"}, "status"),
        ("/projects/NM/tickets", {"title": "x", "priority": "critical"}, "priority"),
        ("/projects/NM/tickets", {"title": "x", "labels": ["Bad Label"]}, "labels.0"),
        (
            "/projects/NM/tickets",
            {"title": "x", "labels": [f"x{i}" for i in range(21)]},
            "labels",
        ),
        (
            "/projects/NM/tickets",
            {"title": "x", "links": [{"url": f"/docs/{i}"} for i in range(21)]},
            "links",
        ),
        (
            "/projects/NM/tickets",
            {"title": "x", "links": [{"url": "http://example.org"}]},
            "links.0.url",
        ),
        (
            "/projects/NM/tickets",
            {"title": "x", "links": [{"url": "//example.org"}]},
            "links.0.url",
        ),
        (
            "/projects/NM/tickets",
            {"title": "x", "links": [{"url": "/x", "title": "x" * 201}]},
            "links.0.title",
        ),
        (
            "/projects/NM/tickets",
            {"title": "x", "links": [{"url": "/x", "kind": "file"}]},
            "links.0.kind",
        ),
        (
            "/projects/NM/tickets",
            {"title": "x", "body": "é" * (512 * 1024 + 1)},
            "body",
        ),
        ("/projects/NM/docs", {"title": "x" * 201}, "title"),
        ("/tickets/NM-1/comments", {"body": "é" * (32 * 1024 + 1)}, "body"),
    ],
)
def test_invalid_create_fields(client, path, payload, field):
    error = result(client.post(f"{API}{path}", json=payload), 422)
    assert error.keys() == {"detail", "code"}
    assert error["code"] == "invalid_request" and error["detail"].startswith(
        f"{field}:"
    )


def test_invalid_query_patch_and_json_shape(client):
    for query in (
        {"status": "todo,open"},
        {"priority": "invalid"},
        {"q": "x" * 257},
        {"limit": 0},
        {"limit": 201},
        {"label": "Bad!"},
    ):
        error = result(client.get(TICKETS, params=query), 422)
        assert error["code"] == "invalid_request" and error["detail"].startswith(
            next(iter(query))
        )
    for patch in (
        {"version": "1", "name": " x "},
        {"version": True, "name": "x"},
        {"version": 1},
        {"version": 1, "name": None},
        {"name": "x"},
    ):
        assert (
            result(client.patch(PROJECT, json=patch), 422)["code"] == "invalid_request"
        )
    assert result(client.delete(TICKET), 422)["code"] == "invalid_request"
    assert result(client.delete(f"{API}/docs/id"), 422)["code"] == "invalid_request"
    assert (
        result(
            client.post(
                f"{API}/projects",
                content="{oops",
                headers={"Content-Type": "application/json"},
            ),
            422,
        )["code"]
        == "invalid_request"
    )
    for after in ("-1", "x", "9223372036854775808", "1" * 5000):
        error = result(client.get(EVENTS, params={"after": after}), 400)
        assert error["code"] == "bad_cursor" and "after" in error["detail"]
    assert result(client.get(EVENTS, params={"after": 2**63 - 1})) == {
        "events": [],
        "next_after": 2**63 - 1,
        "has_more": False,
    }


def test_event_cursor_drains_burst_with_deleted_gaps(client):
    create_project(client)
    create_project(client, key="OT")
    create_ticket(client)
    for i in range(201):
        storage.create_ticket("OT", TicketCreate(title=f"task {i}"), LOCAL)
    create_ticket(client)
    first = result(client.get(EVENTS))
    assert first["has_more"] and first["next_after"] == 200
    assert [e["id"] for e in first["events"]] == list(range(1, 201))
    batch = result(client.delete(PROJECT, params={"version": 1}))
    result(client.delete(f"{API}/trash/{batch['id']}"), 204)  # purge takes NM's events
    second = result(client.get(EVENTS, params={"after": first["next_after"]}))
    assert [e["id"] for e in second["events"]] == [201, 202]
    assert not second["has_more"] and second["next_after"] == 202
    assert result(client.get(EVENTS, params={"after": 204})) == {
        "events": [],
        "next_after": 204,
        "has_more": False,
    }


def test_outbox_failure_rolls_back_writes(client, database):
    create_project(client)
    with closing(sqlite3.connect(database)) as db:
        db.execute(
            "CREATE TRIGGER break_outbox BEFORE INSERT ON events BEGIN SELECT RAISE(ABORT, 'outbox failed'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="outbox failed"):
            storage.create_ticket(
                "NM", TicketCreate(title="not committed", labels=["test"]), LOCAL
            )
        assert len(result(client.get(TICKETS))["items"]) == 0
        assert result(client.get(EVENTS))["events"] == []
        db.execute("DROP TRIGGER break_outbox")
        ticket = create_ticket(client, labels=["old"], links=[{"url": "/old"}])
        assert ticket["number"] == 1
        doc = create_doc(client)
        before = result(client.get(EVENTS))
        db.execute(
            "CREATE TRIGGER break_outbox BEFORE INSERT ON events BEGIN SELECT RAISE(ABORT, 'outbox failed'); END"
        )
        for write in (
            lambda: storage.update_ticket(
                "NM-1",
                TicketPatch(version=1, labels=["new"], links=[], status="done"),
                LOCAL,
            ),
            lambda: storage.add_comment("NM-1", "uncommitted", LOCAL),
            lambda: storage.trash_project("NM", 1, LOCAL),
        ):
            with pytest.raises(sqlite3.IntegrityError, match="outbox failed"):
                write()
            assert result(client.get(TICKET)) == ticket
            assert result(client.get(f"{API}/docs/{doc['id']}")) == doc
            assert result(client.get(f"{TICKET}/comments"))["total"] == 0
            assert result(client.get(EVENTS)) == before
            assert result(client.get(PROJECT))["version"] == 1


def test_busy_timeout_maps_to_retryable_503(client, database, monkeypatch):
    monkeypatch.setattr(nm_core.db, "BUSY_TIMEOUT", 0.001)
    create_project(client)
    with closing(sqlite3.connect(database)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        response = client.post(f"{PROJECT}/tickets", json={"title": "busy"})
        error = result(response, 503)
        assert error["code"] == "database_busy" and "retry" in error["detail"]
        assert response.headers["Retry-After"] == "1"
    assert create_ticket(client)["number"] == 1


def race_writes(monkeypatch, first, second):
    """Overlap two storage calls on real connections and control who gets the lock first."""
    first_begin, first_read, second_begin, release = Event(), Event(), Event(), Event()
    connect = storage.connect
    connections = []
    mutex = Lock()

    def observe_connection(service):
        db = connect(service)
        with mutex:
            connections.append(db)
            ordinal = len(connections)

        def trace(sql):
            if ordinal == 1 and sql == "BEGIN IMMEDIATE":
                first_begin.set()
            if ordinal == 1 and sql.startswith("SELECT") and not first_read.is_set():
                first_read.set()
                release.wait(5)
            if ordinal == 2 and sql == "BEGIN IMMEDIATE":
                second_begin.set()

        db.set_trace_callback(trace)
        return db

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
        patch.setattr(storage, "connect", observe_connection)
        started = pool.submit(first)
        try:
            assert first_read.wait(4), "first writer never reached its transaction read"
            assert first_begin.is_set(), "first writer read before BEGIN IMMEDIATE"
            waiting = pool.submit(second)
            assert second_begin.wait(4), "second writer never reached BEGIN IMMEDIATE"
        finally:
            release.set()
        results = []
        for future in (started, waiting):
            try:
                results.append(future.result(timeout=10))
            except TaskError as exc:
                results.append(exc)
        assert len(connections) == 2 and connections[0] is not connections[1]
    return results


@pytest.mark.parametrize("child_kind", ["ticket", "doc"])
@pytest.mark.parametrize("delete_first", [False, True])
def test_two_connections_create_vs_project_delete(
    client, database, monkeypatch, child_kind, delete_first
):
    project = create_project(client)

    def create():
        if child_kind == "ticket":
            return storage.create_ticket(
                "NM",
                TicketCreate(title="racing", labels=["race"], links=[{"url": "/race"}]),
                LOCAL,
            )
        return storage.create_doc("NM", DocCreate(title="racing"), LOCAL)

    def delete():
        return storage.trash_project("NM", project["version"], LOCAL)

    if delete_first:
        deleted, created = race_writes(monkeypatch, delete, create)
        assert isinstance(created, TaskError)
        assert created.status == 404 and created.body["code"] == "project_not_found"
    else:
        created, deleted = race_writes(monkeypatch, create, delete)
        assert created["title"] == "racing"
    assert deleted["root_type"] == "project"
    assert result(client.get(PROJECT), 404)["code"] == "project_not_found"
    assert result(client.get(EVENTS))["events"][-1]["kind"] == "project_deleted"
    # A child created first goes to Trash in the project's batch; none escapes it.
    with closing(sqlite3.connect(database)) as db:
        for table in ("tickets", "docs"):
            assert db.execute(
                f"SELECT count(*) FROM {table} WHERE trash_batch_id IS NOT ?",
                (deleted["id"],),
            ).fetchone() == (0,)


@pytest.mark.parametrize("delete_first", [False, True])
def test_two_connections_ticket_update_vs_project_delete(
    client, monkeypatch, delete_first
):
    project = create_project(client)
    ticket = create_ticket(client)

    def update():
        return storage.update_ticket(
            "NM-1", TicketPatch(version=ticket["version"], status="done"), LOCAL
        )

    def delete():
        return storage.trash_project("NM", project["version"], LOCAL)

    if delete_first:
        deleted, updated = race_writes(monkeypatch, delete, update)
        assert isinstance(updated, TaskError)
        assert updated.status == 404 and updated.body["code"] == "ticket_not_found"
    else:
        updated, deleted = race_writes(monkeypatch, update, delete)
        assert updated["status"] == "done" and updated["version"] == 2
    assert deleted["root_type"] == "project"
    assert result(client.get(TICKET), 404)["code"] == "ticket_not_found"
    assert result(client.get(EVENTS))["events"][-1]["kind"] == "project_deleted"


@pytest.mark.parametrize("delete_first", [False, True])
def test_two_connections_arc_delete_vs_ticket_assignment(
    client, monkeypatch, delete_first
):
    create_project(client)
    arc = create_arc(client)
    ticket = create_ticket(client)

    def assign():
        return storage.update_ticket(
            "NM-1",
            TicketPatch(version=ticket["version"], arc_id=arc["id"]),
            LOCAL,
        )

    def delete():
        return storage.trash_arc(arc["id"], arc["version"], LOCAL)

    if delete_first:
        deleted, assigned = race_writes(monkeypatch, delete, assign)
        assert isinstance(assigned, TaskError)
        assert assigned.status == 404 and assigned.body["code"] == "arc_not_found"
    else:
        assigned, deleted = race_writes(monkeypatch, assign, delete)
        assert assigned["arc"]["id"] == arc["id"]
    assert deleted["root_type"] == "arc"
    assert result(client.get(TICKET))["arc"] is None


def test_two_connections_concurrent_ticket_creation_get_distinct_numbers(
    client, monkeypatch
):
    create_project(client)

    def create():
        return storage.create_ticket("NM", TicketCreate(title="concurrent"), LOCAL)

    first, second = race_writes(monkeypatch, create, create)
    assert (first["key"], second["key"]) == ("NM-1", "NM-2")
    assert [e["ticket_key"] for e in result(client.get(EVENTS))["events"]] == [
        "NM-1",
        "NM-2",
    ]


def bulk(client, tickets, expect=200, **changes):
    items = [{"key": key, "version": version} for key, version in tickets]
    response = client.patch(TICKETS, json={"tickets": items, "changes": changes})
    return result(response, expect)


def task_changes(database):
    with closing(sqlite3.connect(database)) as db:
        return db.execute(
            "SELECT entity_id, op, version FROM task_changes ORDER BY id"
        ).fetchall()


def test_bulk_edit_matches_single_updates(client, database):
    create_project(client)
    arc = create_arc(client)
    # NM-1..3 take the bulk edit; NM-4..6 start identical and take single updates.
    starts = [
        {"status": "todo", "labels": ["keep", "old"]},
        {"status": "done", "labels": []},
        {"status": "backlog", "labels": ["old"], "arc_id": arc["id"]},
    ]
    for fields in starts * 2:
        create_ticket(client, **fields)
    feed_start = result(client.get(EVENTS))["next_after"]
    changes_start = len(task_changes(database))

    edited = bulk(
        client,
        [(f"nm-{n} ", 1) for n in (1, 2, 3)],
        status="done",
        priority="high",
        add_labels=["release"],
        remove_labels=["old"],
    )["items"]
    for n, fields in zip((4, 5, 6), starts):
        labels = sorted({*fields["labels"]} - {"old"} | {"release"})
        single = {"version": 1, "status": "done", "priority": "high", "labels": labels}
        result(client.patch(f"{TICKETS}/NM-{n}", json=single))

    assert [(i["key"], i["outcome"]) for i in edited] == [
        ("NM-1", "updated"),
        ("NM-2", "updated"),
        ("NM-3", "updated"),
    ]
    for item, n in zip(edited, (4, 5, 6)):
        twin = result(client.get(f"{TICKETS}/NM-{n}"))
        assert item["ticket"] == result(client.get(f"{TICKETS}/{item['key']}"))
        for field in ("status", "priority", "labels", "arc", "version"):
            assert item["ticket"][field] == twin[field]
        assert item["ticket"]["version"] == 2
    feed = result(client.get(EVENTS, params={"after": feed_start}))["events"]
    by_key = {}
    for event in feed:
        by_key.setdefault(event["ticket_key"], []).append(
            (event["kind"], event["title"].replace(event["ticket_key"], "KEY"))
        )
    assert (
        by_key["NM-1"]
        == by_key["NM-4"]
        == [("ticket_status_changed", "moved KEY to done: Ship tracker")]
    )
    assert "NM-2" not in by_key and "NM-5" not in by_key
    assert by_key["NM-3"] == by_key["NM-6"]
    rows = task_changes(database)[changes_start:]
    assert [(op, version) for _, op, version in rows] == [("update", 2)] * 6
    ids = [i["ticket"]["id"] for i in edited]
    assert [entity for entity, _, _ in rows[:3]] == ids

    unassigned = bulk(client, [("NM-3", 2)], arc_id=None)["items"][0]["ticket"]
    assert unassigned["arc"] is None and unassigned["version"] == 3
    assigned = bulk(client, [("NM-1", 2), ("NM-3", 3)], arc_id=arc["id"])["items"]
    assert [i["ticket"]["arc"]["id"] for i in assigned] == [arc["id"]] * 2


def test_bulk_edit_is_all_or_nothing_with_per_item_outcomes(client, database):
    create_project(client)
    arc = create_arc(client)
    create_ticket(client)
    stale = create_ticket(client)
    stale = result(
        client.patch(f"{TICKETS}/NM-2", json={"version": 1, "priority": "low"})
    )
    full = create_ticket(client, labels=[f"l{n}" for n in range(20)])
    create_project(client, key="XY")
    other = result(
        client.post(f"{API}/projects/XY/tickets", json={"title": "Other"}), 201
    )
    before = [result(client.get(f"{TICKETS}/{k}")) for k in ("NM-1", "NM-2", "NM-3")]
    feed = result(client.get(EVENTS))
    changes = task_changes(database)

    error = bulk(
        client,
        [("NM-1", 1), ("NM-2", 1), ("NM-404", 1), ("XY-1", 1)],
        409,
        status="done",
        arc_id=arc["id"],
    )
    assert error["code"] == "stale_update" and "current" not in error
    assert error["detail"] == (
        "NM-2 conflict, NM-404 not_found, XY-1 invalid; no ticket was changed."
    )
    outcomes = {item["key"]: item for item in error["items"]}
    assert [i["key"] for i in error["items"]] == ["NM-1", "NM-2", "NM-404", "XY-1"]
    assert outcomes["NM-1"] == {"key": "NM-1", "outcome": "not_applied"}
    assert outcomes["NM-2"]["outcome"] == "conflict"
    assert outcomes["NM-2"]["current"] == {
        k: v for k, v in stale.items() if k != "body"
    }
    assert outcomes["NM-404"]["code"] == "ticket_not_found"
    assert outcomes["XY-1"]["code"] == "arc_project_mismatch"
    assert other["version"] == 1

    # The single-update label cap applies to each ticket's resulting labels.
    error = bulk(client, [("NM-1", 1), ("NM-3", 1)], 422, add_labels=["extra"])
    assert error["code"] == "invalid_request"
    assert [i["outcome"] for i in error["items"]] == ["not_applied", "invalid"]
    assert "labels" in error["items"][1]["detail"] and full["version"] == 1

    assert [
        result(client.get(f"{TICKETS}/{k}")) for k in ("NM-1", "NM-2", "NM-3")
    ] == before
    assert result(client.get(EVENTS)) == feed
    assert task_changes(database) == changes


def test_bulk_edit_retry_after_success_conflicts_without_reapplying(client, database):
    create_project(client)
    create_ticket(client, labels=["a"])
    create_ticket(client)
    request = {
        "tickets": [("NM-1", 1), ("NM-2", 1)],
        "status": "todo",
        "add_labels": ["b"],
    }
    applied = bulk(client, **request)["items"]
    changes, feed = task_changes(database), result(client.get(EVENTS))
    retried = bulk(client, expect=409, **request)
    assert [i["outcome"] for i in retried["items"]] == ["conflict", "conflict"]
    assert [i["current"] for i in retried["items"]] == [
        {k: v for k, v in i["ticket"].items() if k != "body"} for i in applied
    ]
    assert task_changes(database) == changes
    assert result(client.get(EVENTS)) == feed


@pytest.mark.parametrize(
    "body",
    [
        {"tickets": [], "changes": {"status": "done"}},
        {
            "tickets": [{"key": f"NM-{n}", "version": 1} for n in range(1, 202)],
            "changes": {"status": "done"},
        },
        {
            "tickets": [{"key": "NM-1", "version": 1}, {"key": " nm-1", "version": 2}],
            "changes": {"status": "done"},
        },
        {"tickets": [{"key": "NM-1", "version": 1}], "changes": {}},
        {"tickets": [{"key": "NM-1", "version": 1}], "changes": {"add_labels": []}},
        {"tickets": [{"key": "NM-1", "version": 1}], "changes": {"status": None}},
        {"tickets": [{"key": "NM-1", "version": 1}], "changes": {"title": "x"}},
        {"tickets": [{"key": "NM-1", "version": 1}], "changes": {"status": "open"}},
        {"tickets": [{"key": "NM-1", "version": 0}], "changes": {"status": "done"}},
        {"tickets": [{"key": "NM-1"}], "changes": {"status": "done"}},
        {
            "tickets": [{"key": "NM-1", "version": 1}],
            "changes": {"add_labels": ["x"], "remove_labels": ["x"]},
        },
        {
            "tickets": [{"key": "NM-1", "version": 1}],
            "changes": {"add_labels": ["Bad Label"]},
        },
    ],
)
def test_bulk_edit_rejects_invalid_requests(client, database, body):
    create_project(client)
    create_ticket(client)
    changes = task_changes(database)
    error = result(client.patch(TICKETS, json=body), 422)
    assert error["code"] == "invalid_request"
    assert result(client.get(TICKET))["version"] == 1
    assert task_changes(database) == changes


def test_bulk_edit_failure_mid_batch_rolls_back_every_write(client, database):
    create_project(client)
    first, second = create_ticket(client), create_ticket(client)
    changes = task_changes(database)
    with closing(sqlite3.connect(database)) as db:
        db.execute(
            """CREATE TRIGGER break_outbox BEFORE INSERT ON events
                WHEN NEW.ticket_key = 'NM-2' BEGIN SELECT RAISE(ABORT, 'outbox failed'); END"""
        )
        edit = TicketBulkEdit.model_validate(
            {
                "tickets": [
                    {"key": "NM-1", "version": 1},
                    {"key": "NM-2", "version": 1},
                ],
                "changes": {"status": "done", "add_labels": ["x"]},
            }
        )
        with pytest.raises(sqlite3.IntegrityError, match="outbox failed"):
            storage.bulk_edit_tickets(edit, LOCAL)
    assert result(client.get(TICKET)) == first
    assert result(client.get(f"{TICKETS}/NM-2")) == second
    assert task_changes(database) == changes


def bulk_done(*versions):
    tickets = [{"key": f"NM-{n}", "version": v} for n, v in enumerate(versions, 1)]
    edit = {"tickets": tickets, "changes": {"status": "done"}}
    return lambda: storage.bulk_edit_tickets(TicketBulkEdit.model_validate(edit), LOCAL)


@pytest.mark.parametrize("single_first", [False, True])
def test_two_connections_bulk_edit_vs_single_update(
    client, database, monkeypatch, single_first
):
    create_project(client)
    create_ticket(client)
    create_ticket(client)
    changes = task_changes(database)

    def single():
        return storage.update_ticket(
            "NM-2", TicketPatch(version=1, priority="urgent"), LOCAL
        )

    if single_first:
        updated, edited = race_writes(monkeypatch, single, bulk_done(1, 1))
        assert updated["version"] == 2
        assert edited.status == 409
        assert [i["outcome"] for i in edited.body["items"]] == [
            "not_applied",
            "conflict",
        ]
        assert result(client.get(TICKET))["status"] == "backlog"
        assert len(task_changes(database)) == len(changes) + 1
    else:
        edited, updated = race_writes(monkeypatch, bulk_done(1, 1), single)
        assert [i["ticket"]["version"] for i in edited["items"]] == [2, 2]
        assert isinstance(updated, TaskError) and updated.status == 409
        assert updated.body["current"]["status"] == "done"
        assert len(task_changes(database)) == len(changes) + 2
    assert result(client.get(f"{TICKETS}/NM-2"))["version"] == 2


@pytest.mark.parametrize("delete_first", [False, True])
def test_two_connections_bulk_edit_vs_project_delete(
    client, database, monkeypatch, delete_first
):
    project = create_project(client)
    create_ticket(client)
    create_ticket(client)

    def delete():
        return storage.trash_project("NM", project["version"], LOCAL)

    if delete_first:
        deleted, edited = race_writes(monkeypatch, delete, bulk_done(1, 1))
        assert edited.status == 404
        assert [i["outcome"] for i in edited.body["items"]] == ["not_found"] * 2
    else:
        edited, deleted = race_writes(monkeypatch, bulk_done(1, 1), delete)
        assert [i["outcome"] for i in edited["items"]] == ["updated"] * 2
    assert deleted["root_type"] == "project"
    assert result(client.get(TICKET), 404)["code"] == "ticket_not_found"
    assert result(client.get(EVENTS))["events"][-1]["kind"] == "project_deleted"
    with closing(sqlite3.connect(database)) as db:
        assert db.execute(
            "SELECT count(*) FROM tickets WHERE trash_batch_id IS NOT ?",
            (deleted["id"],),
        ).fetchone() == (0,)


def test_bulk_edit_200_tickets_commits_all_versions_and_changes(client, database):
    create_project(client)
    tickets = [create_ticket(client, status="todo") for _ in range(200)]
    before = len(task_changes(database))
    changed = bulk(
        client, [(row["key"], row["version"]) for row in tickets], status="done"
    )
    assert len(changed["items"]) == 200
    assert all(item["outcome"] == "updated" for item in changed["items"])
    assert {row["ticket"]["id"] for row in changed["items"]} == {
        row["id"] for row in tickets
    }
    assert {
        (row["ticket"]["version"], row["ticket"]["status"]) for row in changed["items"]
    } == {(2, "done")}
    assert set(task_changes(database)[before:]) == {
        (row["id"], "update", 2) for row in tickets
    }


def test_event_context_status_and_legacy_defaults(client, database):
    create_project(client)
    arc = create_arc(client, title="Activity context")
    ticket = create_ticket(client, arc_id=arc["id"], status="todo", body="Description")
    moved = result(
        client.patch(
            TICKET, json={"version": ticket["version"], "status": "in_progress"}
        )
    )
    result(client.patch(TICKET, json={"version": moved["version"], "status": "done"}))
    feed = result(client.get(EVENTS))
    sequence = feed["events"][1]["id"]
    url = f"{EVENTS}/{sequence}/context"
    context = result(client.get(url))
    assert (context["before_status"], context["after_status"]) == (
        "todo",
        "in_progress",
    )
    assert context["ticket"]["status"] == "done"
    assert context["ticket"]["arc"] == ticket["arc"]
    assert context["comments"] == []
    assert (
        result(client.get(url, headers={"X-Forwarded-Host": "example.test"}), 404)[
            "code"
        ]
        == "ticket_not_found"
    )

    # Re-create the pre-context schema with the existing rows, then start twice.
    with closing(sqlite3.connect(database)) as db, db:
        for column in ("before_status", "after_status", "comment_id"):
            db.execute(f"ALTER TABLE events DROP COLUMN {column}")
    storage.initialize()
    storage.initialize()
    assert result(client.get(EVENTS)) == {
        **feed,
        "events": [
            {**event, "before_status": None, "after_status": None}
            for event in feed["events"]
        ],
    }
    legacy = result(client.get(url))
    assert (legacy["before_status"], legacy["after_status"], legacy["comment_id"]) == (
        None,
        None,
        None,
    )
    assert legacy["ticket"] == context["ticket"]


@pytest.mark.parametrize(
    "aspect", ["description", "comment", "conversation", "ceiling"]
)
def test_event_context_complete(client, aspect):
    create_project(client)
    body = "🙂" * (262144 if aspect == "ceiling" else 4097)
    create_ticket(client, body=body)
    comment = "€" * (21000 if aspect == "ceiling" else 3000)
    count = 17 if aspect == "ceiling" else 9
    comments = [
        result(client.post(f"{TICKET}/comments", json={"body": comment}), 201)
        for _ in range(count)
    ]
    sequence = result(client.get(EVENTS))["events"][0]["id"]
    response = client.get(f"{EVENTS}/{sequence}/context")
    if aspect == "ceiling":
        assert response.status_code == 413
        assert response.json()["code"] == "detail_too_large"
    else:
        context = result(response)
        if aspect == "description":
            assert context["ticket"]["body"] == body
        elif aspect == "comment":
            assert context["comments"][-1]["body"] == comment
        else:
            assert [c["id"] for c in context["comments"]] == [
                c["comment"]["id"] for c in comments
            ]


def test_event_context_trashed_ticket(client):
    create_project(client)
    ticket = create_ticket(client)
    url = f"{EVENTS}/{result(client.get(EVENTS))['events'][0]['id']}/context"
    assert result(client.get(TICKET))["body"] == ticket["body"]
    for sequence in ("garbage", "9223372036854775808", "999"):
        assert (
            result(client.get(f"{EVENTS}/{sequence}/context"), 404)["code"]
            == "ticket_not_found"
        )
    trash = result(client.delete(TICKET, params={"version": ticket["version"]}))
    assert result(client.get(url), 404)["code"] == "ticket_not_found"
    result(client.delete(f"{API}/trash/{trash['id']}"), 204)
    assert result(client.get(url), 404)["code"] == "ticket_not_found"
