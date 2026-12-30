from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from nm_core.db import connect
from nm_svc_activity import store
from nm_svc_activity.app import app
from nm_svc_activity.model import Event, utc_timestamp

ROUTE = "/activity/api/events"
AT = "2026-12-01T01:00:00Z"
OLD_EVENTS = """
    CREATE TABLE events (
        id INTEGER PRIMARY KEY,
        source TEXT NOT NULL,
        kind TEXT NOT NULL,
        title TEXT NOT NULL,
        url TEXT,
        scope TEXT,
        actor TEXT,
        occurred_at TEXT NOT NULL,
        external_id TEXT NOT NULL,
        extra TEXT NOT NULL,
        UNIQUE (source, external_id)
    )
"""


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))


@pytest.fixture
def client(data):
    store.initialize()
    with closing(TestClient(app)) as client:  # Do not start scheduled pollers.
        yield client


def _store(*events: Event) -> None:
    with closing(connect("activity")) as db, db:
        store.upsert_events(db, list(events))


def _event(external_id, source="github", at=AT):
    return Event(source, "push", external_id, None, None, None, at, external_id, {})


def _ingest(**fields):
    body = {
        "source": "schedule",
        "kind": "morning-brief",
        "title": "morning brief",
        "occurred_at": "2026-12-17T08:00:00-05:00",
        "external_id": "morning-brief:2026-12-17",
        "extra": {"slot": "08:00", "count": 3, "late": False, "note": None},
    }
    return {**body, **fields}


def test_rebuild_keeps_ids_and_runs_once(data):
    with closing(connect("activity")) as db, db:
        db.execute(OLD_EVENTS)
        db.executemany(
            "INSERT INTO events (id, source, kind, title, occurred_at, external_id, extra)"
            " VALUES (?, 'github', 'push', ?, ?, ?, '{}')",
            [(id, f"t{id}", AT, f"e{id}") for id in (3, 7, 42)],
        )
    store.initialize()
    store.initialize()
    with closing(connect("activity")) as db:
        sql = db.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'events'"
        ).fetchone()[0]
        rows = db.execute(
            "SELECT id, external_id, received_at FROM events ORDER BY id"
        ).fetchall()
        indexes = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'events'"
            )
        }
    assert "AUTOINCREMENT" in sql
    assert [tuple(row) for row in rows] == [
        (3, "e3", None),
        (7, "e7", None),
        (42, "e42", None),
    ]
    assert {"events_timeline", "events_kind_timeline"} <= indexes
    _store(_event("new"))
    assert store.get_event(43)["external_id"] == "new"


def test_deleting_the_newest_event_never_reuses_its_id(data):
    store.initialize()
    _store(_event("a"), _event("b"))
    newest = store.external_ids("github", "push", 1)
    with closing(connect("activity")) as db:
        top = db.execute("SELECT max(id) FROM events").fetchone()[0]
    store.delete_events("github", newest)
    _store(_event("c"))
    with closing(connect("activity")) as db:
        assert db.execute("SELECT max(id) FROM events").fetchone()[0] == top + 1


def test_poll_duplicates_do_not_burn_ids(data):
    # A webhook plus a backstop poll sees each event twice; a burned id is a false
    # watcher gap.
    store.initialize()
    _store(_event("a"))
    _store(_event("a"), _event("b"), _event("b"))
    _store(_event("a"), _event("c"))
    with closing(connect("activity")) as db:
        ids = [row[0] for row in db.execute("SELECT id FROM events ORDER BY id")]
        seq = db.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'events'"
        ).fetchone()[0]
    assert (ids, seq) == ([1, 2, 3], 3), "duplicate upserts burned ids"


def test_after_cursor_is_ascending_by_id(client):
    # Insertion order differs from time order: a poller stores older events late.
    _store(_event("late", at="2026-12-03T00:00:00Z"))
    _store(_event("early", at="2026-11-01T00:00:00Z"))
    _store(_event("mid", at="2026-12-02T00:00:00Z"))
    first = client.get(ROUTE, params={"after": 0, "limit": 2}).json()
    assert [e["external_id"] for e in first["events"]] == ["late", "early"]
    assert first["events"][0]["extra"] == {}
    assert first["events"][0]["received_at"]
    cursor = first["events"][-1]["id"]
    rest = client.get(ROUTE, params={"after": cursor}).json()
    assert [e["external_id"] for e in rest["events"]] == ["mid"]
    assert rest["next"] is None
    both = client.get(ROUTE, params={"after": 0, "before": cursor})
    assert both.status_code == 422


def test_ingest_stores_once(client):
    first = client.post(ROUTE, json=_ingest())
    again = client.post(ROUTE, json=_ingest(title="changed"))
    assert first.status_code == again.status_code == 200
    assert first.json()["created"] is True
    assert again.json() == {"id": first.json()["id"], "created": False}
    event = store.get_event(first.json()["id"])
    assert event["title"] == "morning brief"
    assert event["occurred_at"] == "2026-12-17T13:00:00.000000Z"
    assert event["extra"] == {"slot": "08:00", "count": 3, "late": False, "note": None}


@pytest.mark.parametrize(
    "fields",
    [
        {"source": "unknown"},
        {"source": "github", "kind": "push"},
        {"source": "neenmachine", "kind": "deploy"},
        {"kind": "account_low"},
        {"unexpected": 1},
        {"extra": {"nested": {"a": 1}}},
        {"extra": {"list": [1]}},
        {"extra": {"big": "x" * 2000, "big2": "x" * 2000, "big3": "x" * 200}},
        {"occurred_at": "2026-12-17T08:00:00"},
        {"title": "x" * 501},
        {"url": "javascript:alert(1)"},
        {"extra": {"auth": "token ghp_" + "a" * 30}},
        {"extra": {"line": "password=hunter22"}},
        {"extra": {"api_key": "abcdef123456"}},
        {"extra": {"password": "hunter22"}},
        {"occurred_at": "0001-01-01T00:00:00+01:00"},
        {"occurred_at": "9999-12-31T23:59:59-01:00"},
        {"title": "see https://user:pass@example.test/"},
    ],
)
def test_ingest_refuses(client, fields):
    response = client.post(ROUTE, json=_ingest(**fields))
    assert response.status_code == 422
    assert client.get(ROUTE, params={"after": 0}).json()["events"] == []


def test_ingest_improvement_kinds_allowlisted_and_deduped(client):
    cases = [
        (
            "schedule",
            "improvement-review",
            "improvement-review:2026-W52",
            {"slot": "2026-W52", "trigger_kind": "scheduled"},
        ),
        (
            "agent",
            "improvement_batch_ready",
            "improvement_batch_ready:BAT-001",
            {"batch_id": "BAT-001", "slot": "2026-W52", "proposal_count": 2},
        ),
        (
            "agent",
            "improvement_applied",
            "improvement_applied:IMP-001:1",
            {"proposal_id": "IMP-001", "target_kind": "skill", "state": "applied"},
        ),
        (
            "agent",
            "improvement_failed",
            "improvement_failed:IMP-002:1",
            {"proposal_id": "IMP-002", "target_kind": "code", "state": "failed"},
        ),
        (
            "agent",
            "improvement_rolled_back",
            "improvement_rolled_back:IMP-001:2",
            {"proposal_id": "IMP-001", "target_kind": "skill", "state": "rolled_back"},
        ),
    ]
    for source, kind, external_id, extra in cases:
        payload = _ingest(
            source=source,
            kind=kind,
            title=f"{kind} metadata",
            external_id=external_id,
            extra=extra,
        )
        first = client.post(ROUTE, json=payload)
        again = client.post(ROUTE, json=payload)
        assert first.status_code == again.status_code == 200
        assert first.json()["created"] is True
        assert again.json() == {"id": first.json()["id"], "created": False}

    # Cross-source mismatches and secret-bearing payloads remain rejected.
    for bad in (
        {"source": "agent", "kind": "improvement-review"},
        {"source": "schedule", "kind": "improvement_batch_ready"},
        {
            "source": "agent",
            "kind": "improvement_batch_ready",
            "extra": {"batch_id": "BAT-999", "leak": "sk-1234567890abcdef1234"},
        },
    ):
        assert client.post(ROUTE, json=_ingest(**bad)).status_code == 422


def test_ingest_personal_reminder_kind_allowlisted_and_deduped(client):
    payload = _ingest(
        source="agent",
        kind="personal_reminder",
        title="personal reminder due",
        external_id="personal_reminder:commitment:cmt_abc123:v1:commitment_due_1d",
        extra={
            "record_type": "commitment",
            "record_id": "cmt_abc123",
            "record_version": 1,
            "stage": "commitment_due_1d",
        },
    )
    first = client.post(ROUTE, json=payload)
    again = client.post(ROUTE, json=payload)
    assert first.status_code == again.status_code == 200
    assert first.json()["created"] is True
    assert again.json() == {"id": first.json()["id"], "created": False}

    # Duplicate ingest must not burn AUTOINCREMENT ids and create cursor gaps.
    next_event = client.post(
        ROUTE,
        json={
            **payload,
            "external_id": "personal_reminder:commitment:cmt_abc123:v1:commitment_due_day",
            "extra": {**payload["extra"], "stage": "commitment_due_day"},
        },
    )
    assert next_event.status_code == 200
    assert next_event.json() == {"id": first.json()["id"] + 1, "created": True}

    # Cross-source mismatch and secret-bearing payloads are rejected.
    for bad in (
        {"source": "schedule", "kind": "personal_reminder"},
        {
            "source": "agent",
            "kind": "personal_reminder",
            "extra": {
                "record_type": "person",
                "record_id": "per_abc123",
                "record_version": 1,
                "stage": "sk-1234567890abcdef1234",
            },
        },
    ):
        assert client.post(ROUTE, json=_ingest(**bad)).status_code == 422


def test_prune_keeps_newest_per_source(data):
    store.initialize()
    old = datetime.now(UTC) - timedelta(days=100)
    recent = utc_timestamp(datetime.now(UTC) - timedelta(days=1))
    _store(
        *(
            _event(f"g{i}", at=utc_timestamp(old + timedelta(minutes=i)))
            for i in range(store.KEEP_PER_SOURCE + 2)
        ),
        _event("g-recent", at=recent),
        _event("n-old", source="neenmachine", at=utc_timestamp(old)),
    )
    store.prune_events()
    with closing(connect("activity")) as db:
        kept = {row[0] for row in db.execute("SELECT external_id FROM events")}
    assert len(kept) == store.KEEP_PER_SOURCE + 1
    assert {"g-recent", "n-old", f"g{store.KEEP_PER_SOURCE + 1}"} <= kept
    assert not {"g0", "g1", "g2"} & kept
