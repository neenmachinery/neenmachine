import io
import json
import re
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from nm_core.db import connect
from nm_svc_activity import neenmachine, store
from nm_svc_activity.app import app
from nm_svc_activity.model import Event
from nm_svc_activity.neenmachine import _artifact_events, _diff


def test_snapshot_transitions():
    early = "2026-11-30T09:00:00+00:00"
    failed = "2026-11-30T10:00:00+00:00"
    observed = "2026-11-30T10:05:00.000000Z"

    def snapshot(revision, health, status, at):
        return {
            "revision": revision,
            "services": [
                {
                    "name": "hello",
                    "health": {"state": health},
                    "schedule": [
                        {"name": "heartbeat", "status": status, "last_run_at": at},
                    ],
                },
            ],
        }

    before = snapshot("aaaaaaa", "up", "error", early)
    events, cursor = _diff(before, 12, 10, None, observed)
    assert events == []
    events, cursor = _diff(before, 12, 10, cursor, observed)
    assert events == []

    after = snapshot("bbbbbbb", "down", "error", failed)
    events, cursor = _diff(after, 9, 10, cursor, observed)
    assert [event.kind for event in events] == [
        "deploy",
        "service_down",
        "run_failed",
        "disk_low",
    ]
    assert events[0].url is None

    assert events[2].occurred_at == "2026-11-30T10:00:00.000000Z"
    events, cursor = _diff(after, 8, 10, cursor, observed)
    assert events == []

    events, cursor = _diff(
        snapshot("unknown", "up", "unreadable", None), 10, 10, cursor, observed
    )
    assert [event.kind for event in events] == ["service_up"]
    events, _ = _diff(
        snapshot("bbbbbbb", "up", "error", failed),
        7,
        10,
        cursor,
        "2026-11-30T10:20:00.000000Z",
    )
    assert [event.kind for event in events] == ["disk_low"]


def test_artifact_listing_maps_uploads_with_stable_ids():
    # Two uploads of the same content are distinct events.
    first_id, second_id = "a" * 32, "b" * 32
    uploaded = {
        "id": first_id,
        "name": "notes.pdf",
        "sha256": "same-content",
        "created_at": "2026-12-01T06:30:00+01:00",
        "raw_url": f"/artifacts/api/files/{first_id}/raw",
    }
    second = {**uploaded, "id": second_id}
    listing = {"items": [second, {**uploaded, "created_at": "invalid"}, uploaded]}
    events = _artifact_events(listing, "/artifacts")
    assert [event.external_id for event in events] == [
        f"artifact_uploaded:{second_id}",
        f"artifact_uploaded:{first_id}",
    ]
    assert _artifact_events({"items": [uploaded]}, "/artifacts") == events[1:]
    event = events[0]
    assert (event.source, event.kind, event.scope) == (
        "neenmachine",
        "artifact_uploaded",
        "artifacts",
    )
    assert (event.title, event.occurred_at, event.url) == (
        "uploaded notes.pdf",
        "2026-12-01T05:30:00.000000Z",
        f"/artifacts/{second_id}",
    )


_GONE = (404, {"detail": "Artifact not found"})


# (artifacts API reply per id, or an exception for the whole service; ids kept)
@pytest.mark.parametrize(
    "replies, kept",
    [
        ({"a": _GONE, "b": (200, {"id": "b"})}, {"b"}),
        # A different 404 (wrong route, another app on the port) proves nothing.
        ({"a": (404, {"detail": "Not Found"}), "b": _GONE}, {"a"}),
        # Artifacts is down: every event stays.
        ({"a": (500, {}), "b": (503, {})}, {"a", "b"}),
        (ConnectionRefusedError(), {"a", "b"}),
    ],
)
def test_upload_events_of_deleted_artifacts_are_pruned(
    tmp_path, monkeypatch, replies, kept
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    ids = {name: name * 32 for name in "ab"}
    with closing(connect("activity")) as db, db:
        store.upsert_events(
            db,
            [
                Event(
                    "neenmachine",
                    "artifact_uploaded",
                    f"uploaded {name}",
                    f"/artifacts/{artifact_id}",
                    "artifacts",
                    None,
                    f"2026-12-01T0{i}:00:00Z",
                    f"artifact_uploaded:{artifact_id}",
                    {},
                )
                for i, (name, artifact_id) in enumerate(ids.items())
            ],
        )

    class Connection:
        def __init__(self, host, port, timeout):
            pass

        def request(self, method, path):
            assert method == "GET"
            if isinstance(replies, Exception):
                raise replies
            name = path.rsplit("/", 1)[1][0]
            self.status, self.body = replies[name]

        def getresponse(self):
            response = io.BytesIO(json.dumps(self.body).encode())
            response.status = self.status
            return response

        def close(self):
            pass

    monkeypatch.setattr(neenmachine.http.client, "HTTPConnection", Connection)
    neenmachine._prune_artifacts()
    remaining = store.external_ids("neenmachine", "artifact_uploaded", 10)
    assert remaining == [
        f"artifact_uploaded:{ids[name]}" for name in "ba" if name in kept
    ]


def test_upload_burst_between_polls_is_paged_back_to_the_last_seen_upload(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    # Newest first, like the artifacts listing; the oldest one was seen last poll.
    files = [
        {"id": f"{i:032x}", "name": f"f{i}", "created_at": "2026-12-01T06:30:00+00:00"}
        for i in range(400, -1, -1)
    ]

    class Connection:
        def __init__(self, host, port, timeout):
            pass

        def request(self, method, path):
            query = dict(p.split("=") for p in path.split("?")[1].split("&"))
            offset = int(query.get("offset", 0))
            self.items = files[offset : offset + int(query["limit"])]

        def getresponse(self):
            body = {"items": self.items, "folders": []}
            response = io.BytesIO(json.dumps(body).encode())
            response.status = 200
            return response

        def close(self):
            pass

    monkeypatch.setattr(neenmachine.http.client, "HTTPConnection", Connection)
    # The first run takes only the newest page and does not backfill history.
    assert len(neenmachine._poll_artifacts()) == 50
    with closing(connect("activity")) as db, db:
        store.upsert_events(db, _artifact_events({"items": files[-1:]}, "/artifacts"))

    events = neenmachine._poll_artifacts()
    with closing(connect("activity")) as db, db:
        store.upsert_events(db, events)
    stored = store.external_ids("neenmachine", "artifact_uploaded", 1000)
    assert len(stored) == len(set(stored)) == 401

    # The next poll sees nothing new and adds no duplicates.
    events = neenmachine._poll_artifacts()
    with closing(connect("activity")) as db, db:
        store.upsert_events(db, events)
    assert len(store.external_ids("neenmachine", "artifact_uploaded", 1000)) == 401


def test_scratch_uploads_stay_out_of_activity(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    scratch = "5" * 32

    def file(i, folder):
        at = "2026-12-01T06:30:00+00:00"
        return {"id": f"{i:032x}", "name": f"f{i}", "created_at": at, "f": folder}

    # Newest first: a sync burst lands after the one real upload since last poll.
    files = [file(i, scratch) for i in range(1502, 2, -1)]
    files += [file(2, None), file(1, None)]
    with closing(connect("activity")) as db, db:
        store.upsert_events(db, _artifact_events({"items": files[-1:]}, "/artifacts"))

    class Connection:
        def __init__(self, host, port, timeout):
            pass

        def request(self, method, path):
            query = dict(p.split("=") for p in path.split("?")[1].split("&"))
            if "folder" in query:
                self.body = {
                    "items": [],
                    "folders": [{"id": scratch, "name": "scratch"}],
                }
                return
            assert query["exclude"] == scratch
            kept = [f for f in files if f["f"] != scratch]
            offset = int(query["offset"])
            self.body = {"items": kept[offset : offset + int(query["limit"])]}

        def getresponse(self):
            response = io.BytesIO(json.dumps(self.body).encode())
            response.status = 200
            return response

        def close(self):
            pass

    monkeypatch.setattr(neenmachine.http.client, "HTTPConnection", Connection)
    events = neenmachine._poll_artifacts()
    new = {event.external_id for event in events} - set(
        store.external_ids("neenmachine", "artifact_uploaded", 10)
    )
    assert new == {f"artifact_uploaded:{2:032x}"}


_TASK_AT = "2026-12-01T06:30:00.000000Z"
_OLD_CURSOR = {"revision": "old", "services": {}, "runs": {}, "disk_low": False}
_UPLOAD = Event(
    "neenmachine",
    "artifact_uploaded",
    "uploaded notes",
    "/artifacts/test",
    "artifacts",
    None,
    _TASK_AT,
    "artifact_uploaded:test",
    {},
)


def _task_row(seq, kind="ticket_created", title="created NM-12: ship tracker"):
    deleted = kind == "project_deleted"
    return {
        "id": seq,
        "kind": kind,
        "ticket_key": None if deleted else "NM-12",
        "title": title,
        "project_key": "OLD" if deleted else "NM",
        "url": "/tasks?view=projects&q=OLD"
        if deleted
        else "/tasks?view=tickets&project=NM&id=NM-12",
        "author": {"name": "Ada", "login": None if deleted else "ada"},
        "occurred_at": _TASK_AT,
    }


@pytest.fixture
def task_feed(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_ACTIVITY_DISK_LOW_PERCENT", "0")
    monkeypatch.setattr(
        neenmachine,
        "_dashboard",
        lambda path: (
            {"revision": "new", "services": []}
            if path == "/api/services"
            else {"doctor": None, "backup": {"newest_at": None}}
        ),
    )
    monkeypatch.setattr(neenmachine, "_poll_artifacts", lambda: [_UPLOAD])
    monkeypatch.setattr(neenmachine, "_prune_artifacts", lambda: None)
    store.initialize()
    manifest = neenmachine.load_manifest(neenmachine._TASKS_MANIFEST)

    def install(reply):
        requests = []

        class Connection:
            def __init__(self, host, port, timeout):
                assert (host, port, timeout) == ("127.0.0.1", manifest.port, 5)

            def request(self, method, path):
                assert method == "GET"
                match = re.fullmatch(
                    r"/tasks/api/events\?after=([0-9]+)&limit=200", path
                )
                assert match is not None
                self.after = int(match[1])
                requests.append(self.after)

            def getresponse(self):
                body = reply(self.after)
                response = io.BytesIO(
                    body if isinstance(body, bytes) else json.dumps(body).encode()
                )
                response.status = 200
                return response

            def close(self):
                pass

        monkeypatch.setattr(neenmachine.http.client, "HTTPConnection", Connection)
        return requests

    return install


def _paged(rows):
    def reply(after):
        remaining = [row for row in rows if row["id"] > after]
        page = remaining[:200]
        return {
            "events": page,
            "next_after": page[-1]["id"] if page else after,
            "has_more": len(remaining) > 200,
        }

    return reply


def test_task_events_migrate_cursor_map_and_deduplicate_on_retry(task_feed):
    rows = [
        _task_row(2),
        _task_row(5, "ticket_status_changed", "moved NM-12 to done: ship tracker"),
        _task_row(8, "ticket_commented", "commented on NM-12: ship tracker"),
        _task_row(10, "project_deleted", "deleted project OLD"),
    ]
    requested = task_feed(_paged(rows))
    old_cursor = json.dumps(_OLD_CURSOR)
    events, cursor = neenmachine.poll(old_cursor)
    assert requested == [0]
    assert json.loads(cursor) == {**_OLD_CURSOR, "revision": "new", "tasks_after": 10}
    assert events[2:] == [
        Event(
            "neenmachine",
            row["kind"],
            row["title"],
            row["url"],
            row["project_key"],
            "Ada",
            _TASK_AT,
            f"task_event:{row['id']}",
            {},
        )
        for row in rows
    ]
    with closing(connect("activity")) as db, db:
        store.upsert_events(db, events)
        retried, _ = neenmachine.poll(old_cursor)
        store.upsert_events(db, retried)
    assert neenmachine.poll(cursor) == ([_UPLOAD], cursor)
    assert requested == [0, 0, 10]

    with closing(TestClient(app)) as client:  # Do not start scheduled pollers.
        for row in rows:
            response = client.get(
                "/activity/api/events",
                params={"source": "neenmachine", "kind": row["kind"]},
            )
            assert response.status_code == 200
            assert [event["title"] for event in response.json()["events"]] == [
                row["title"]
            ]


def test_task_burst_drains_one_page_per_poll_with_sparse_ids(task_feed):
    ids = list(range(2, 809, 2))
    requested = task_feed(_paged([_task_row(seq) for seq in ids]))
    cursor = None
    for start in range(0, len(ids), 200):
        events, cursor = neenmachine.poll(cursor)
        expected = ids[start : start + 200]
        assert [
            event.external_id for event in events if event.kind == "ticket_created"
        ] == [f"task_event:{seq}" for seq in expected]
        assert json.loads(cursor)["tasks_after"] == expected[-1]
    assert requested == [0, 400, 800]


@pytest.mark.parametrize(
    "failure",
    [
        "outage",
        "invalid json",
        "late invalid row",
        "bad cursor",
        "bad has_more",
        "repeated id",
    ],
)
def test_invalid_task_page_keeps_cursor_and_other_sources(task_feed, caplog, failure):
    def reply(after):
        if failure == "outage":
            raise ConnectionRefusedError
        if failure == "invalid json":
            return b'{"events":[invalid]}'
        page = _paged([_task_row(after + 1), _task_row(after + 2)])(after)
        if failure == "late invalid row":
            page["events"][1]["url"] = "/artifacts"
        elif failure == "bad cursor":
            page["next_after"] += 1
        elif failure == "bad has_more":
            page["has_more"] = True
        elif failure == "repeated id":
            page["events"][1]["id"] = after + 1
            page["next_after"] = after + 1
        return page

    requested = task_feed(reply)
    events, cursor = neenmachine.poll(json.dumps({**_OLD_CURSOR, "tasks_after": 17}))
    assert requested == [17]
    assert json.loads(cursor) == {**_OLD_CURSOR, "revision": "new", "tasks_after": 17}
    assert [event.kind for event in events] == ["deploy", "artifact_uploaded"]
    assert events[1] == _UPLOAD
    assert caplog.messages == ["skipping tasks activity: could not read tasks events"]
