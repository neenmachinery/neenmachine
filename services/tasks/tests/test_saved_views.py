import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from nm_svc_tasks import storage
from nm_svc_tasks.app import app
from nm_svc_tasks.model import Author, TaskError, ViewFilter, ViewPatch
from pydantic import ValidationError
from test_tasks import race_writes

API = "/tasks/api"
VIEWS = f"{API}/views"


@pytest.fixture
def database(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    return tmp_path / "tasks" / "tasks.db"


@pytest.fixture
def client(database):
    with TestClient(app) as client:
        yield client


def result(response, status=200):
    assert response.status_code == status, response.text
    return None if status == 204 else response.json()


def create(client, name, expect=201, **filter):
    return result(client.post(VIEWS, json={"name": name, "filter": filter}), expect)


def rows(database, sql):
    with closing(sqlite3.connect(database)) as db:
        return db.execute(sql).fetchall()


def test_view_crud_with_version_preconditions_and_change_rows(client, database):
    view = create(client, " Urgent work ", project="nm", status=["todo"])
    assert view["name"] == "Urgent work" and view["version"] == 1
    assert view["filter"] == {
        "project": "NM",
        "status": ["todo"],
        "priority": [],
        "label": [],
        "arc": None,
        "q": "",
        "view": None,
    }
    assert view["query"] == "project=NM&status=todo"
    assert view["url"] == "/tasks?view=tickets&project=NM&status=todo"
    assert result(client.get(f"{VIEWS}/{view['id']}")) == view
    assert result(client.get(f"{VIEWS}/URGENT WORK")) == view
    listed = result(client.get(VIEWS, params={"q": "urgent"}))
    assert listed["items"] == [view] and listed["total"] == 1

    renamed = result(
        client.patch(f"{VIEWS}/urgent work", json={"version": 1, "name": "Hot"})
    )
    assert (renamed["name"], renamed["version"]) == ("Hot", 2)
    assert renamed["filter"] == view["filter"]
    stale = result(client.patch(f"{VIEWS}/Hot", json={"version": 1, "filter": {}}), 409)
    assert stale["code"] == "stale_update" and stale["current"] == renamed
    refiltered = result(
        client.patch(f"{VIEWS}/Hot", json={"version": 2, "filter": {"view": "history"}})
    )
    assert refiltered["url"] == "/tasks?view=history" and refiltered["version"] == 3
    assert result(client.patch(f"{VIEWS}/Hot", json={"version": 3}), 422)

    assert result(client.delete(f"{VIEWS}/Hot", params={"version": 2}), 409)[
        "code"
    ] == ("stale_update")
    result(client.delete(f"{VIEWS}/Hot", params={"version": 3}), 204)
    assert result(client.get(f"{VIEWS}/Hot"), 404)["code"] == "view_not_found"
    assert result(client.get(VIEWS))["items"] == []

    changes = result(client.get(f"{API}/changes", params={"after": 0}))["items"]
    assert [(c["entity_type"], c["op"], c["version"]) for c in changes] == [
        ("view", "create", 1),
        ("view", "update", 2),
        ("view", "update", 3),
        ("view", "delete", None),
    ]
    assert {(c["entity_id"], c["project_id"]) for c in changes} == {(view["id"], "")}
    assert result(client.get(f"{API}/events"))["events"] == []


def test_view_names_collide_case_insensitively_and_spare_built_ins(client):
    first = create(client, "Café")
    for taken in ("café", " CAFÉ ", "Cafe\u0301", "Active", "history"):
        error = create(client, taken, 409)
        assert error["code"] == "duplicate_view_name", taken
    assert result(client.get(f"{VIEWS}/cafe\u0301"))["id"] == first["id"]
    # Renaming a view to another spelling of its own name is not a collision.
    same = result(client.patch(f"{VIEWS}/café", json={"version": 1, "name": "CAFÉ"}))
    assert same["name"] == "CAFÉ"
    other = create(client, "NM / triage")
    assert result(client.get(f"{VIEWS}/nm / triage"))["id"] == other["id"]
    clash = client.patch(f"{VIEWS}/{other['id']}", json={"version": 1, "name": "café"})
    assert result(clash, 409)["code"] == "duplicate_view_name"
    for bad in ("", "   ", "x" * 101, "tab\there", "0" * 32):
        create(client, bad, 422)


@pytest.mark.parametrize(
    "filter",
    [
        {"cursor": "abc"},
        {"limit": 5},
        {"id": "0" * 32},
        {"labels": ["x"]},
        {"status": "todo"},
        {"status": ["open"]},
        {"priority": ["critical"]},
        {"label": ["Bad label"]},
        {"label": [f"l{i}" for i in range(21)]},
        {"arc": "nope"},
        {"project": "N"},
        {"q": "x" * 257},
        {"view": "tickets"},
    ],
)
def test_view_filter_accepts_only_the_ticket_list_parameters(client, filter):
    assert create(client, "bad", 422, **filter)["code"] == "invalid_request"


def test_view_filter_is_stored_canonically(client, database):
    create(
        client,
        "canonical",
        status=["todo", "backlog", "todo"],
        label=["zeta", "alpha"],
        priority=[],
        q="",
    )
    assert rows(database, "SELECT filter FROM saved_views") == [
        ('{"label":["alpha","zeta"],"status":["backlog","todo"]}',)
    ]


URLS = [
    ({}, "/tasks?view=tickets"),
    ({"view": "active"}, "/tasks?view=active"),
    (
        {
            "project": "NM",
            "status": ["todo", "in_progress"],
            "priority": ["urgent", "high"],
            "label": ["ux", "backend"],
            "arc": "a" * 32,
            "q": "a b~*,'é",
            "view": "history",
        },
        # What the browser's URLSearchParams writes for these values.
        "/tasks?view=history&project=NM&status=todo%2Cin_progress&priority=high%2Curgent"
        "&label=backend&label=ux&arc=" + "a" * 32 + "&q=a+b%7E*%2C%27%C3%A9",
    ),
]


@pytest.mark.parametrize(("filter", "url"), URLS)
def test_view_url_round_trips_through_the_tasks_page_query(filter, url):
    view_filter = ViewFilter.model_validate(filter)
    assert view_filter.url() == url
    assert ViewFilter.from_url(url) == view_filter
    assert ViewFilter.from_url(url).url() == url


@pytest.mark.parametrize(
    "url",
    ["/tasks?view=tickets&id=" + "0" * 32, "/tasks?view=projects", "/tasks?q=a&q=b"],
)
def test_view_url_refuses_what_is_not_a_ticket_filter(url):
    with pytest.raises((ValidationError, ValueError)):
        ViewFilter.from_url(url)


def test_a_view_query_lists_the_same_tickets_as_the_filter(client):
    result(client.post(f"{API}/projects", json={"key": "NM", "name": "M"}), 201)
    arc = result(client.post(f"{API}/projects/NM/arcs", json={"title": "a"}), 201)
    for title, fields in [
        ("hit one", {"status": "todo", "priority": "high", "labels": ["ux"]}),
        ("hit two", {"status": "todo", "priority": "high", "labels": ["ux", "be"]}),
        ("wrong label", {"status": "todo", "priority": "high", "labels": ["be"]}),
        ("wrong status", {"status": "done", "priority": "high", "labels": ["ux"]}),
        ("miss", {"status": "todo", "priority": "high", "labels": ["ux"]}),
    ]:
        if title.startswith("hit"):
            fields["arc_id"] = arc["id"]
        ticket = {"title": title, **fields}
        result(client.post(f"{API}/projects/NM/tickets", json=ticket), 201)
    view = create(
        client,
        "hits",
        project="NM",
        status=["todo"],
        priority=["high"],
        label=["ux"],
        arc=arc["id"],
        q="hit",
        view="active",
    )
    listed = result(client.get(f"{API}/tickets?{view['query']}"))
    assert [t["title"] for t in listed["items"]] == ["hit two", "hit one"]
    direct = client.get(
        f"{API}/tickets",
        params={
            "project": "NM",
            "status": "todo",
            "priority": "high",
            "label": "ux",
            "arc": arc["id"],
            "q": "hit",
            "view": "active",
        },
    )
    assert result(direct) == listed


@pytest.mark.parametrize("rename_first", [False, True])
def test_two_connections_update_the_same_view(client, monkeypatch, rename_first):
    view = create(client, "shared")
    local = Author("local")

    def rename():
        return storage.update_view(
            "shared", ViewPatch(version=1, name="renamed"), local
        )

    def refilter():
        patch = ViewPatch(version=1, filter=ViewFilter(view="active"))
        return storage.update_view(view["id"], patch, local)

    first, second = race_writes(
        monkeypatch, *((rename, refilter) if rename_first else (refilter, rename))
    )
    assert first["version"] == 2
    assert isinstance(second, TaskError) and second.body["code"] == "stale_update"
    assert second.body["current"] == first
    stored = result(client.get(f"{VIEWS}/{view['id']}"))
    assert stored == first
    assert (stored["name"] == "renamed") is rename_first


def test_two_connections_claim_the_same_name(client, monkeypatch):
    local = Author("local")
    create(client, "one")
    create(client, "two")

    def claim(ref):
        return lambda: storage.update_view(
            ref, ViewPatch(version=1, name="Same"), local
        )

    first, second = race_writes(monkeypatch, claim("one"), claim("two"))
    assert first["name"] == "Same"
    assert (
        isinstance(second, TaskError) and second.body["code"] == "duplicate_view_name"
    )
    names = [v["name"] for v in result(client.get(VIEWS))["items"]]
    assert names == ["Same", "two"]
