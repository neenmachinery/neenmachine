import base64
import random
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from nm_svc_tasks import storage
from nm_svc_tasks.app import app

TICKETS = "/tasks/api/tickets"
NOW = datetime.now(UTC)


def stamp(value):
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    with TestClient(app) as client:
        yield client


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def create(client, project="NM", **fields):
    response = client.post(
        f"/tasks/api/projects/{project}/tickets", json={"title": "Ship", **fields}
    )
    assert response.status_code == 201, response.text
    return response.json()


def project(client, key="NM"):
    response = client.post("/tasks/api/projects", json={"key": key, "name": key})
    assert response.status_code == 201, response.text


def walk(client, params, between=lambda page: None):
    keys, cursor = [], {}
    for _ in range(1000):
        page = ok(client.get(TICKETS, params={**params, **cursor}))
        keys += [ticket["key"] for ticket in page["items"]]
        assert page["has_more"] == (page["next_cursor"] is not None)
        if not page["has_more"]:
            return keys
        cursor = {"cursor": page["next_cursor"]}
        between(page)
    pytest.fail("the cursor walk did not end")


def set_updated(database, key, when):
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "UPDATE tickets SET updated_at = ? WHERE number = ?",
            (stamp(when), int(key.split("-")[1])),
        )


def test_cursor_has_no_duplicates_or_skips_under_inserts_and_updates(client):
    project(client)
    before = [create(client)["key"] for _ in range(7)]
    changes = iter(range(100))

    def between(page):
        create(client)  # new tickets sort before the cursor and belong to a refresh
        seen = {ticket["key"] for ticket in page["items"]}
        for key in (before[0], before[-1]):  # one already seen, one not yet seen
            n = next(changes)
            current = ok(client.get(f"{TICKETS}/{key}"))
            response = client.patch(
                f"{TICKETS}/{key}",
                json={"version": current["version"], "title": f"edit {n}"},
            )
            assert response.status_code == 200, (seen, response.text)

    keys = walk(client, {"limit": 2}, between)
    assert keys == before[::-1]


def test_pages_follow_the_queue_status_then_most_urgent_then_newest(client):
    project(client)
    for status, priority in [
        ("done", "urgent"),  # NM-1
        ("todo", "low"),  # NM-2
        ("backlog", "none"),  # NM-3
        ("todo", "urgent"),  # NM-4
        ("todo", "low"),  # NM-5
        ("in_progress", "high"),  # NM-6
        ("canceled", "none"),  # NM-7
    ]:
        create(client, status=status, priority=priority)
    order = ["NM-3", "NM-4", "NM-5", "NM-2", "NM-6", "NM-1", "NM-7"]
    assert walk(client, {"limit": 2}) == order


def test_a_status_change_mid_walk_moves_the_ticket_and_a_refetch_shows_it_once(client):
    project(client)
    for status in ("backlog", "todo", "todo", "done"):
        create(client, status=status)
    moves = iter([("NM-1", "canceled"), ("NM-4", "backlog")])

    def between(page):
        key, status = next(moves, (None, None))
        if key:
            current = ok(client.get(f"{TICKETS}/{key}"))
            patch = {"version": current["version"], "status": status}
            assert client.patch(f"{TICKETS}/{key}", json=patch).status_code == 200

    # NM-1 was seen in backlog and is seen again in canceled; the client dedupes by id.
    # NM-4 moved behind the cursor, so only the refetch shows it.
    assert walk(client, {"limit": 1}, between) == ["NM-1", "NM-3", "NM-2", "NM-1"]
    assert walk(client, {"limit": 1}) == ["NM-4", "NM-3", "NM-2", "NM-1"]


def test_garbage_and_tampered_cursors_are_400(client):
    project(client)
    for _ in range(3):
        create(client)
    cursor = ok(client.get(TICKETS, params={"limit": 1}))["next_cursor"]
    raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
    tampered = base64.urlsafe_b64encode(raw.replace(b" ", b"' OR 1=1 --", 1)).decode()
    for bad in ("x", "!!!!", "0", cursor[:-3], tampered, "w" * 256, "w" * 4000):
        response = client.get(TICKETS, params={"cursor": bad})
        assert response.status_code == 400, bad
        assert response.json()["code"] == "bad_cursor"
    assert client.get(TICKETS, params={"offset": 2}).json()["code"] == "offset_removed"
    assert client.get(TICKETS, params={"limit": 201}).status_code == 422
    assert client.get(TICKETS, params={"view": "all"}).status_code == 422


def test_active_and_history_split_done_and_canceled_at_seven_days(
    client, tmp_path, monkeypatch
):
    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(storage, "datetime", FrozenClock)
    project(client)
    database = tmp_path / "tasks" / "tasks.db"
    horizon = NOW - timedelta(days=7)
    cases = {
        "NM-1": ("todo", horizon - timedelta(days=90)),
        "NM-2": ("done", NOW - timedelta(days=6)),
        "NM-3": ("done", NOW - timedelta(days=8)),
        "NM-4": ("canceled", NOW - timedelta(days=6)),
        "NM-5": ("canceled", NOW - timedelta(days=8)),
        "NM-6": ("in_progress", horizon - timedelta(days=1)),
        "NM-7": ("done", horizon),
        "NM-8": ("canceled", horizon - timedelta(microseconds=1)),
    }
    for key, (status, when) in cases.items():
        create(client, status=status)
        set_updated(database, key, when)
    assert sorted(walk(client, {"view": "active"})) == [
        "NM-1",
        "NM-2",
        "NM-4",
        "NM-6",
        "NM-7",
    ]
    assert sorted(walk(client, {"view": "history"})) == ["NM-3", "NM-5", "NM-8"]
    assert sorted(walk(client, {})) == list(cases)
    assert walk(client, {"view": "history", "q": "nm-5"}) == ["NM-5"]


def test_filters_combine_with_the_cursor(client):
    project(client)
    project(client, "OPS")
    for n in range(9):
        create(
            client,
            status=("todo", "done")[n % 2],
            priority=("high", "low", "high")[n % 3],
            labels=["bug"] if n % 4 else [],
        )
        create(client, "OPS", status="todo", priority="high", labels=["bug"])
    expected = [
        f"NM-{n + 1}" for n in reversed(range(9)) if n % 2 == 0 and n % 3 != 1 and n % 4
    ]
    params = {
        "project": "nm",
        "status": "todo",
        "priority": "high",
        "label": "bug",
        "view": "active",
        "limit": 1,
    }
    assert walk(client, params) == expected
    assert len(walk(client, {"limit": 3, "q": "ship"})) == 18


# The 50,000-row fixture: every list shape the active and history views send must
# walk an index in cursor order (no temporary sort, no full table scan).
PLANS = {
    "all": {},
    "active": {"view": "active"},
    "history": {"view": "history"},
    "project active": {"project": "P3", "view": "active"},
    "project history": {"project": "P3", "view": "history"},
    "project arc": {"project": "P3", "arc": "ARC"},
    "unassigned": {"project": "P3", "arc": "none"},
    "status priority": {"status": "todo,in_progress", "priority": "urgent"},
    "label": {"label": "bug", "view": "active"},
    "search": {"q": "needle", "view": "history"},
}


def fill(database, rows=50_000, projects=20):
    """Insert a deterministic task history directly; returns one arc id of P3."""
    rng = random.Random(17)
    start = NOW - timedelta(days=730)
    with closing(sqlite3.connect(database)) as db, db:
        audit = (stamp(start), stamp(start), "fixture", "fixture")
        project_ids = [f"{n:032x}" for n in range(projects)]
        db.executemany(
            """INSERT INTO projects(id, key, name, next_ticket_number, archived_at,
                created_at, updated_at, created_by, updated_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (pid, f"P{n}", f"P{n}", rows, None if n % 10 else stamp(start), *audit)
                for n, pid in enumerate(project_ids)
            ],
        )
        arcs = [f"{n + 1:031x}a" for n in range(projects * 5)]
        db.executemany(
            """INSERT INTO arcs(id, project_id, title, status, created_at, updated_at,
                created_by, updated_by) VALUES (?, ?, 'arc', 'active', ?, ?, ?, ?)""",
            [(arc, project_ids[n // 5], *audit) for n, arc in enumerate(arcs)],
        )
        tickets, labels = [], []
        for n in range(rows):
            age = (rows - n) / rows
            created = start + timedelta(days=730 * (1 - age), seconds=n)
            # most old work is finished; most recent work is open
            status = (
                rng.choice(("done", "done", "done", "canceled", "todo"))
                if age > 0.05
                else rng.choice(("backlog", "todo", "in_progress", "done"))
            )
            updated = min(created + timedelta(days=rng.random() * 20), NOW)
            pid = rng.randrange(projects)
            arc = arcs[pid * 5 + rng.randrange(5)] if rng.random() < 0.6 else None
            ticket_id = f"{n:032x}"
            tickets.append(
                (
                    ticket_id,
                    project_ids[pid],
                    arc,
                    n + 1,
                    "needle" if n % 199 == 0 else f"ticket {n}",
                    status,
                    rng.choice(("none", "low", "medium", "high", "urgent")),
                    stamp(created),
                    stamp(updated),
                )
            )
            if n % 3 == 0:
                labels.append((ticket_id, "bug"))
        db.executemany(
            """INSERT INTO tickets(id, project_id, arc_id, number, title, status, priority,
                created_at, updated_at, created_by, updated_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'fixture', 'fixture')""",
            tickets,
        )
        db.executemany("INSERT INTO ticket_labels VALUES (?, ?)", labels)
    return arcs[15]


class Planned:
    """A connection that records EXPLAIN QUERY PLAN for each ticket list query."""

    def __init__(self, db, plans):
        self._db, self._plans = db, plans

    def __getattr__(self, name):
        return getattr(self._db, name)

    def __enter__(self):
        return self._db.__enter__()

    def __exit__(self, *exc):
        return self._db.__exit__(*exc)

    def execute(self, sql, params=()):
        if "AS status_key" in sql:
            plan = self._db.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
            self._plans.append([row["detail"] for row in plan])
        return self._db.execute(sql, params)


def planned_queries(client, monkeypatch, tmp_path):
    arc = fill(tmp_path / "tasks" / "tasks.db")
    connect = storage._connection
    plans = []
    monkeypatch.setattr(storage, "_connection", lambda: Planned(connect(), plans))
    for name, params in PLANS.items():
        params = {**params, "limit": 50}
        if params.get("arc") == "ARC":
            params["arc"] = arc
        first = ok(client.get(TICKETS, params=params))
        assert first["items"] and first["has_more"], name
        ok(client.get(TICKETS, params={**params, "cursor": first["next_cursor"]}))
        yield name, plans[-2:]


def test_list_queries_use_indexes_on_50k_rows(client, monkeypatch, tmp_path):
    for name, pages in planned_queries(client, monkeypatch, tmp_path):
        for plan in pages:
            text = "\n".join(plan)
            assert "TEMP B-TREE" not in text, (name, text)
            ticket_steps = [step for step in plan if " t " in f" {step} "]
            assert ticket_steps and all("INDEX" in step for step in ticket_steps), (
                name,
                text,
            )


def test_active_walk_keeps_the_cutoff_of_its_first_page(client, tmp_path, monkeypatch):
    project(client)
    create(client, status="done")  # NM-1, the oldest, so it is on the last page
    set_updated(tmp_path / "tasks" / "tasks.db", "NM-1", NOW - timedelta(days=3))
    for _ in range(2):
        create(client)

    def later(page):  # the horizon passes NM-1 while the walk runs
        monkeypatch.setattr(storage, "ACTIVE_HORIZON", timedelta(days=1))

    assert walk(client, {"view": "active", "limit": 1}, later) == [
        "NM-3",
        "NM-2",
        "NM-1",
    ]
    assert walk(client, {"view": "active"}) == ["NM-3", "NM-2"]
