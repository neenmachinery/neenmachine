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
    neenmachine.prune_artifacts()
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
    events, cursor = neenmachine._poll_artifacts()
    assert len(events) == 50
    assert cursor == files[0]["id"]
    with closing(connect("activity")) as db, db:
        store.upsert_events(db, _artifact_events({"items": files[-1:]}, "/artifacts"))

    events, cursor = neenmachine._poll_artifacts()
    with closing(connect("activity")) as db, db:
        store.upsert_events(db, events)
    stored = store.external_ids("neenmachine", "artifact_uploaded", 1000)
    assert len(stored) == len(set(stored)) == 401

    # The next poll sees nothing new and adds no duplicates.
    events, _ = neenmachine._poll_artifacts(cursor)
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
            if "exclude" not in query and query.get("limit") == "1":
                self.body = {
                    "items": files[:1],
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
    events, cursor = neenmachine._poll_artifacts()
    assert cursor == f"{1502:032x}"
    new = {event.external_id for event in events} - set(
        store.external_ids("neenmachine", "artifact_uploaded", 10)
    )
    assert new == {f"artifact_uploaded:{2:032x}"}


def test_artifact_poll_tracks_cursor_and_passes_after(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    scratch = "5" * 32

    def file(seq, folder):
        return {
            "id": f"{seq:032x}",
            "name": f"f{seq}",
            "created_at": "2026-12-01T06:30:00+00:00",
            "f": folder,
            "rowid": seq,
        }

    # Newest first: a scratch burst sits above the initial real upload.
    files = [file(5, scratch), file(4, scratch), file(1, None)]
    purged: set[str] = set()
    requests: list[dict[str, str]] = []

    class Connection:
        def __init__(self, host, port, timeout):
            pass

        def request(self, method, path):
            assert method == "GET"
            query = dict(p.split("=") for p in path.split("?")[1].split("&"))
            requests.append(query)
            self.status = 200
            if "folder" in query or (
                "exclude" not in query and query.get("limit") == "1"
            ):
                self.body = {
                    "items": files[:1],
                    "folders": [{"id": scratch, "name": "scratch"}],
                }
                return
            kept = list(files)
            if query.get("exclude") == scratch:
                kept = [f for f in kept if f["f"] != scratch]
            if "after" in query:
                after_id = query["after"]
                if after_id in purged:
                    self.status = 422
                    self.body = {"detail": "Unknown after cursor"}
                    return
                match = next((f["rowid"] for f in files if f["id"] == after_id), None)
                if match is None:
                    self.status = 422
                    self.body = {"detail": "Unknown after cursor"}
                    return
                kept = [f for f in kept if f["rowid"] > match]
            offset = int(query.get("offset", 0))
            self.body = {"items": kept[offset : offset + int(query["limit"])]}

        def getresponse(self):
            response = io.BytesIO(json.dumps(self.body).encode())
            response.status = self.status
            return response

        def close(self):
            pass

    monkeypatch.setattr(neenmachine.http.client, "HTTPConnection", Connection)

    # First run: bounded initial fetch returns the real upload and advances cursor past scratch.
    events, cursor = neenmachine.poll_uploads(None)
    assert [e.external_id for e in events] == [f"artifact_uploaded:{1:032x}"]
    assert cursor == f"{5:032x}"
    with closing(connect("activity")) as db, db:
        store.upsert_events(db, events)

    # Steady state with no new files: probe sees unchanged head and skips the exclude listing.
    requests.clear()
    events, cursor = neenmachine.poll_uploads(cursor)
    assert events == []
    assert cursor == f"{5:032x}"
    assert len(requests) == 1

    # New uploads land (one real upload followed by scratch): poller passes after=<cursor>.
    files = [file(7, scratch), file(6, None), *files]
    requests.clear()
    events, cursor = neenmachine.poll_uploads(cursor)
    assert [e.external_id for e in events] == [f"artifact_uploaded:{6:032x}"]
    assert cursor == f"{7:032x}"
    listing_queries = [q for q in requests if "exclude" in q]
    assert listing_queries == [
        {
            "limit": "200",
            "include_total": "0",
            "exclude": scratch,
            "after": f"{5:032x}",
            "offset": "0",
        }
    ]
    with closing(connect("activity")) as db, db:
        store.upsert_events(db, events)

    # Purged cursor (422): poller falls back cleanly without after, stops at seen, updates cursor.
    purged.add(cursor)
    files = [file(8, None), *files]
    requests.clear()
    events, cursor = neenmachine.poll_uploads(cursor)
    assert {e.external_id for e in events} >= {f"artifact_uploaded:{8:032x}"}
    assert cursor == f"{8:032x}"
    listing_queries = [q for q in requests if "exclude" in q]
    assert any(q.get("after") == f"{7:032x}" for q in listing_queries)
    assert any("after" not in q for q in listing_queries)
    with closing(connect("activity")) as db, db:
        store.upsert_events(db, events)

    # Upgrade path (cursor=None with existing seen events): falls back to newest seen id and saves head.
    files = [file(10, scratch), file(9, None), *files]
    requests.clear()
    events, cursor = neenmachine.poll_uploads(None)
    assert [e.external_id for e in events] == [f"artifact_uploaded:{9:032x}"]
    assert cursor == f"{10:032x}"
    listing_queries = [q for q in requests if "exclude" in q]
    assert listing_queries == [
        {
            "limit": "200",
            "include_total": "0",
            "exclude": scratch,
            "after": f"{8:032x}",
            "offset": "0",
        }
    ]


_TASK_AT = "2026-12-01T06:30:00.000000Z"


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
    monkeypatch.setattr(neenmachine, "_poll_pages", lambda after: ([], after))
    monkeypatch.setattr(neenmachine, "_poll_boards", lambda after: ([], after))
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


def _poll_feeds(tasks=0, pages=0, boards=0):
    """One pass over the sequence feeds as the fast loop runs them: each reads from
    its own cursor, and a failing feed keeps its cursor and does not stop the others."""
    events, after, errors = [], {}, []
    for name, start in (("tasks", tasks), ("pages", pages), ("boards", boards)):
        poll, _ = neenmachine.FEEDS[name]
        try:
            found, cursor = poll(str(start))
        except neenmachine.FeedUnavailable as exc:
            errors.append(str(exc))
            after[name] = start
        else:
            events += found
            after[name] = int(cursor)
    return events, after, errors


def test_task_events_migrate_cursor_map_and_deduplicate_on_retry(task_feed):
    rows = [
        _task_row(2),
        _task_row(5, "ticket_status_changed", "moved NM-12 to done: ship tracker"),
        _task_row(8, "ticket_commented", "commented on NM-12: ship tracker"),
        _task_row(10, "project_deleted", "deleted project OLD"),
    ]
    requested = task_feed(_paged(rows))
    events, after, errors = _poll_feeds()
    assert requested == [0]
    assert (after, errors) == ({"tasks": 10, "pages": 0, "boards": 0}, [])
    assert events == [
        Event(
            "neenmachine",
            row["kind"],
            row["title"],
            row["url"],
            row["project_key"],
            "Ada",
            _TASK_AT,
            f"task_event:{row['id']}",
            {
                "ticket": row["ticket_key"],
                "project": row["project_key"],
                "from_status": None,
                "to_status": None,
            },
        )
        for row in rows
    ]
    with closing(connect("activity")) as db, db:
        store.upsert_events(db, events)
        retried, _, _ = _poll_feeds()
        store.upsert_events(db, retried)
    assert _poll_feeds(**after) == ([], after, [])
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
    after = {}
    for start in range(0, len(ids), 200):
        events, after, _ = _poll_feeds(**after)
        expected = ids[start : start + 200]
        assert [
            event.external_id for event in events if event.kind == "ticket_created"
        ] == [f"task_event:{seq}" for seq in expected]
        assert after["tasks"] == expected[-1]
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
def test_invalid_task_page_keeps_cursor_and_other_sources(task_feed, failure):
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
    events, after, errors = _poll_feeds(tasks=17)
    assert requested == [17]
    assert (events, after) == ([], {"tasks": 17, "pages": 0, "boards": 0})
    assert errors == ["skipping tasks activity: could not read tasks events"]


_PAGE_ID = "1" * 32
_BOARD_ID = "2" * 32
_OP_ID = "3" * 32


def _page_row(
    seq,
    kind="page_published",
    *,
    object_id=_PAGE_ID,
    object_title="Release Notes",
    author="default",
    occurred_at=_TASK_AT,
    version=1,
    restored_from=1,
    note_id=7,
    body="Check section 2",
):
    if author == "default":
        author = {"name": "Ada", "login": "ada@example.org"}
    if kind == "page_published":
        event_title = f"published {object_title}"
        metadata = {"version": version, "object_title": object_title}
    elif kind == "page_updated":
        event_title = f"updated {object_title}"
        metadata = {"version": version, "object_title": object_title}
    elif kind == "page_restored":
        event_title = f"restored {object_title} from version {restored_from}"
        metadata = {
            "version": version,
            "restored_from": restored_from,
            "object_title": object_title,
        }
    elif kind == "page_noted":
        event_title = f"noted {object_title}"
        metadata = {
            "version": version,
            "note_id": note_id,
            "object_title": object_title,
            "body": body,
        }
    else:
        raise AssertionError(f"unexpected page kind {kind}")
    return {
        "id": seq,
        "kind": kind,
        "object_id": object_id,
        "event_title": event_title,
        "author": author,
        "occurred_at": occurred_at,
        "metadata": metadata,
    }


def _board_row(
    seq,
    kind="board_created",
    *,
    object_id=_BOARD_ID,
    object_title="Architecture",
    author="default",
    occurred_at=_TASK_AT,
    revision=0,
    operation_id=_OP_ID,
    change_summary="added API gateway box",
):
    if author == "default":
        author = (
            None
            if kind in ("board_trashed", "board_restored")
            else {"name": "Ada", "login": "ada@example.org"}
        )
    if kind == "board_created":
        event_title = f"created {object_title}"
        metadata = {"revision": revision, "object_title": object_title}
    elif kind == "board_renamed":
        event_title = f"renamed board to {object_title}"
        metadata = {"revision": revision, "object_title": object_title}
    elif kind == "board_updated":
        event_title = f"updated {object_title}"
        metadata = {
            "revision": revision,
            "operation_id": operation_id,
            "object_title": object_title,
            "change_summary": change_summary,
        }
    elif kind == "board_trashed":
        event_title = f"moved {object_title} to trash"
        metadata = {"revision": revision, "object_title": object_title}
    elif kind == "board_restored":
        event_title = f"restored {object_title}"
        metadata = {"revision": revision, "object_title": object_title}
    else:
        raise AssertionError(f"unexpected board kind {kind}")
    return {
        "id": seq,
        "kind": kind,
        "object_id": object_id,
        "event_title": event_title,
        "author": author,
        "occurred_at": occurred_at,
        "metadata": metadata,
    }


@pytest.fixture
def producer_feeds(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    tasks_manifest = neenmachine.load_manifest(neenmachine._TASKS_MANIFEST)
    artifacts_manifest = neenmachine.load_manifest(neenmachine._ARTIFACTS_MANIFEST)
    board_manifest = neenmachine.load_manifest(neenmachine._BOARD_MANIFEST)
    ports = {
        tasks_manifest.port: ("tasks", tasks_manifest.route),
        artifacts_manifest.port: ("pages", artifacts_manifest.route),
        board_manifest.port: ("boards", board_manifest.route),
    }

    def install(*, tasks=None, pages=None, boards=None):
        handlers = {
            "tasks": tasks or _paged([]),
            "pages": pages or _paged([]),
            "boards": boards or _paged([]),
        }
        requests = {"tasks": [], "pages": [], "boards": []}

        class Connection:
            def __init__(self, host, port, timeout):
                assert host == "127.0.0.1" and timeout == 5
                assert port in ports
                self.name, self.route = ports[port]

            def request(self, method, path):
                assert method == "GET"
                match = re.fullmatch(
                    rf"{re.escape(self.route)}/api/events\?after=([0-9]+)&limit=200",
                    path,
                )
                assert match is not None, path
                self.after = int(match[1])
                requests[self.name].append(self.after)

            def getresponse(self):
                result = handlers[self.name](self.after)
                if isinstance(result, tuple):
                    status, body = result
                else:
                    status, body = 200, result
                raw = body if isinstance(body, bytes) else json.dumps(body).encode()
                response = io.BytesIO(raw)
                response.status = status
                return response

            def close(self):
                pass

        monkeypatch.setattr(neenmachine.http.client, "HTTPConnection", Connection)
        return requests

    return install


def test_page_and_board_events_migrate_cursor_map_filter_and_deduplicate(
    producer_feeds,
):
    page_rows = [
        _page_row(
            2,
            "page_published",
            version=1,
            author={"name": "agent", "login": "private-login@example.org"},
        ),
        _page_row(
            5,
            "page_updated",
            object_title="Release Notes v2",
            version=2,
            author={"name": "zeta/editor", "login": None},
        ),
        _page_row(
            8,
            "page_restored",
            version=3,
            restored_from=1,
            author={"name": "Ada", "login": "ada@example.org"},
        ),
        _page_row(
            11,
            "page_noted",
            version=2,
            note_id=42,
            body="secret note body must not leak into extra",
            author=None,
        ),
    ]
    board_rows = [
        _board_row(
            3,
            "board_created",
            revision=0,
            author={"name": "Ada", "login": "ada@example.org"},
        ),
        _board_row(
            6,
            "board_renamed",
            object_title="System Diagram",
            revision=1,
            author={"name": "agent", "login": None},
        ),
        _board_row(
            9,
            "board_updated",
            object_title="System Diagram",
            revision=2,
            operation_id=_OP_ID,
            change_summary="secret board summary must not leak into extra",
            author={"name": "Ada", "login": "ada@example.org"},
        ),
        _board_row(
            12,
            "board_trashed",
            object_title="System Diagram",
            revision=2,
            author=None,
        ),
        _board_row(
            15,
            "board_restored",
            object_title="System Diagram",
            revision=2,
            author=None,
        ),
    ]
    task_rows = [_task_row(4)]
    requested = producer_feeds(
        tasks=_paged(task_rows), pages=_paged(page_rows), boards=_paged(board_rows)
    )
    events, after, errors = _poll_feeds()

    assert requested == {"tasks": [0], "pages": [0], "boards": [0]}
    assert (after, errors) == ({"tasks": 4, "pages": 11, "boards": 15}, [])

    by_id = {event.external_id: event for event in events}
    assert set(by_id) >= {
        "task_event:4",
        "page_event:2",
        "page_event:5",
        "page_event:8",
        "page_event:11",
        "board_event:3",
        "board_event:6",
        "board_event:9",
        "board_event:12",
        "board_event:15",
    }

    assert by_id["page_event:2"] == Event(
        "neenmachine",
        "page_published",
        "published Release Notes",
        None,
        "pages",
        "agent",
        _TASK_AT,
        "page_event:2",
        {"page_id": _PAGE_ID, "version": 1},
    )
    assert by_id["page_event:5"] == Event(
        "neenmachine",
        "page_updated",
        "updated Release Notes v2",
        None,
        "pages",
        "zeta/editor",
        _TASK_AT,
        "page_event:5",
        {"page_id": _PAGE_ID, "version": 2},
    )
    assert by_id["page_event:8"] == Event(
        "neenmachine",
        "page_restored",
        "restored Release Notes from version 1",
        None,
        "pages",
        "Ada",
        _TASK_AT,
        "page_event:8",
        {"page_id": _PAGE_ID, "version": 3},
    )
    assert by_id["page_event:11"] == Event(
        "neenmachine",
        "page_noted",
        "noted Release Notes",
        None,
        "pages",
        None,
        _TASK_AT,
        "page_event:11",
        {"page_id": _PAGE_ID, "version": 2, "note_id": 42},
    )
    assert by_id["board_event:3"] == Event(
        "neenmachine",
        "board_created",
        "created Architecture",
        None,
        "board",
        "Ada",
        _TASK_AT,
        "board_event:3",
        {"board_id": _BOARD_ID, "revision": 0},
    )
    assert by_id["board_event:6"] == Event(
        "neenmachine",
        "board_renamed",
        "renamed board to System Diagram",
        None,
        "board",
        "agent",
        _TASK_AT,
        "board_event:6",
        {"board_id": _BOARD_ID, "revision": 1},
    )
    assert by_id["board_event:9"] == Event(
        "neenmachine",
        "board_updated",
        "updated System Diagram",
        None,
        "board",
        "Ada",
        _TASK_AT,
        "board_event:9",
        {"board_id": _BOARD_ID, "revision": 2, "operation_id": _OP_ID},
    )
    assert by_id["board_event:12"] == Event(
        "neenmachine",
        "board_trashed",
        "moved System Diagram to trash",
        None,
        "board",
        None,
        _TASK_AT,
        "board_event:12",
        {"board_id": _BOARD_ID, "revision": 2},
    )
    assert by_id["board_event:15"] == Event(
        "neenmachine",
        "board_restored",
        "restored System Diagram",
        None,
        "board",
        None,
        _TASK_AT,
        "board_event:15",
        {"board_id": _BOARD_ID, "revision": 2},
    )

    # No private login, note body, change summary, or object title leaks into extra.
    for event in events:
        encoded = json.dumps(event.extra)
        assert "private-login@example.org" not in encoded
        assert "ada@example.org" not in encoded
        assert "secret note body" not in encoded
        assert "secret board summary" not in encoded
        assert "object_title" not in event.extra

    # Replay from old cursor deduplicates cleanly; next poll advances silently.
    with closing(connect("activity")) as db, db:
        store.upsert_events(db, events)
        replayed, _, _ = _poll_feeds()
        store.upsert_events(db, replayed)
    assert _poll_feeds(**after) == ([], after, [])
    assert requested == {"tasks": [0, 0, 4], "pages": [0, 0, 11], "boards": [0, 0, 15]}

    with closing(TestClient(app)) as client:
        sources = client.get("/activity/api/sources").json()
        for kind in (
            "page_published",
            "page_updated",
            "page_restored",
            "page_noted",
            "board_created",
            "board_renamed",
            "board_updated",
            "board_trashed",
            "board_restored",
        ):
            assert kind in sources["kinds"]["neenmachine"]
        for row in [*page_rows, *board_rows]:
            response = client.get(
                "/activity/api/events",
                params={"source": "neenmachine", "kind": row["kind"]},
            )
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            listed = response.json()["events"]
            assert [event["title"] for event in listed] == [row["event_title"]]
            assert "external_id" not in listed[0] and "extra" not in listed[0]
            assert "private-login@example.org" not in response.text
            assert "ada@example.org" not in response.text


def test_page_and_board_feeds_drain_multiple_pages_in_one_poll(producer_feeds):
    page_ids = list(range(2, 902, 2))  # 450 sparse events -> 3 pages (200, 200, 50)
    board_ids = list(range(5, 2030, 5))  # 405 sparse events -> 3 pages (200, 200, 5)
    requested = producer_feeds(
        pages=_paged([_page_row(seq) for seq in page_ids]),
        boards=_paged([_board_row(seq) for seq in board_ids]),
    )
    events, after, _ = _poll_feeds()
    assert requested == {
        "tasks": [0],
        "pages": [0, 400, 800],
        "boards": [0, 1000, 2000],
    }
    assert after["pages"] == page_ids[-1]
    assert after["boards"] == board_ids[-1]
    assert [e.external_id for e in events if e.kind == "page_published"] == [
        f"page_event:{seq}" for seq in page_ids
    ]
    assert [e.external_id for e in events if e.kind == "board_created"] == [
        f"board_event:{seq}" for seq in board_ids
    ]


@pytest.mark.parametrize("failing", ["pages", "boards"])
def test_later_page_failure_preserves_cursor_atomicity_and_isolates_other_producers(
    producer_feeds, failing
):
    page_rows = [_page_row(seq) for seq in range(1, 251)]
    board_rows = [_board_row(seq) for seq in range(1, 251)]
    task_rows = [_task_row(5)]

    def fail_second_page(base_rows):
        paged = _paged(base_rows)

        def reply(after):
            if after >= 200:
                return (503, {"detail": "unavailable"})
            return paged(after)

        return reply

    requested = producer_feeds(
        tasks=_paged(task_rows),
        pages=fail_second_page(page_rows) if failing == "pages" else _paged(page_rows),
        boards=fail_second_page(board_rows)
        if failing == "boards"
        else _paged(board_rows),
    )
    events, after, errors = _poll_feeds()

    if failing == "pages":
        assert requested == {"tasks": [0], "pages": [0, 200], "boards": [0, 200]}
        assert after == {"tasks": 5, "pages": 0, "boards": 250}
        assert not any(e.kind in neenmachine.PAGE_KINDS for e in events)
        assert sum(e.kind == "board_created" for e in events) == 250
        assert sum(e.kind == "ticket_created" for e in events) == 1
        assert errors == ["skipping pages activity: could not read pages events"]
    else:
        assert requested == {"tasks": [0], "pages": [0, 200], "boards": [0, 200]}
        assert after == {"tasks": 5, "pages": 250, "boards": 0}
        assert not any(e.kind in neenmachine.BOARD_KINDS for e in events)
        assert sum(e.kind == "page_published" for e in events) == 250
        assert sum(e.kind == "ticket_created" for e in events) == 1
        assert errors == ["skipping board activity: could not read board events"]

    # Once the failing producer recovers, the next poll replays from cursor 0 and dedupes.
    with closing(connect("activity")) as db, db:
        store.upsert_events(db, events)
        # Pre-seed an earlier event to verify replay dedupe absorbs already-stored rows.
        first_event = (
            neenmachine._page_to_activity_event(
                neenmachine.validate_page_event(page_rows[0])
            )
            if failing == "pages"
            else neenmachine._board_to_activity_event(
                neenmachine.validate_board_event(board_rows[0])
            )
        )
        store.upsert_events(db, [first_event])

    producer_feeds(
        tasks=_paged(task_rows), pages=_paged(page_rows), boards=_paged(board_rows)
    )
    recovered, next_after, _ = _poll_feeds(**after)
    with closing(connect("activity")) as db, db:
        store.upsert_events(db, recovered)
        kind = "page_published" if failing == "pages" else "board_created"
        count = db.execute(
            "SELECT count(*) FROM events WHERE source = 'neenmachine' AND kind = ?",
            (kind,),
        ).fetchone()[0]
    assert count == 250
    assert next_after[failing] == 250


def test_worst_valid_unicode_page_note_commits_and_overlong_metadata_rejects(
    producer_feeds, monkeypatch
):
    worst_title = "🙂" * 200
    worst_body = "🙂" * 4000
    row = _page_row(
        1,
        "page_noted",
        object_title=worst_title,
        version=2**31 - 1,
        note_id=2**63 - 1,
        body=worst_body,
    )
    canonical = json.dumps(
        row["metadata"], ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    assert len(canonical) == 16_880

    producer_feeds(pages=_paged([row]))
    events, after, _ = _poll_feeds()
    assert after["pages"] == 1
    noted = [e for e in events if e.kind == "page_noted"]
    assert len(noted) == 1
    assert noted[0].extra == {
        "page_id": _PAGE_ID,
        "version": 2**31 - 1,
        "note_id": 2**63 - 1,
    }

    # Defensive canonical UTF-8 byte bound enforcement rejects over-limit metadata.
    monkeypatch.setattr(neenmachine, "MAX_ACTIVITY_METADATA_BYTES", 16_879)
    producer_feeds(pages=_paged([row]))
    events2, after2, errors2 = _poll_feeds()
    assert after2["pages"] == 0
    assert not any(e.kind == "page_noted" for e in events2)
    assert errors2 == ["skipping pages activity: could not read pages events"]


@pytest.mark.parametrize("producer", ["pages", "boards"])
@pytest.mark.parametrize(
    "failure",
    [
        "outage",
        "http_500",
        "invalid_json",
        "json_nan",
        "oversized_page",
        "extra_envelope_key",
        "bad_cursor",
        "bad_has_more",
        "repeated_id",
        "bool_id",
        "title_alias",
        "extra_event_key",
        "bad_kind",
        "bad_object_id",
        "bad_event_title_bytes",
        "bad_event_title_control",
        "string_author",
        "null_author_name",
        "missing_author_login_key",
        "overlong_author_login",
        "nonprintable_author",
        "bad_occurred_at",
        "extra_metadata_key",
        "bad_metadata_value",
    ],
)
def test_malformed_producer_feeds_fail_closed_and_preserve_cursor(
    producer_feeds, producer, failure
):
    def make_row(seq):
        return (
            _page_row(seq, "page_noted", note_id=9, body="ok")
            if producer == "pages"
            else _board_row(seq, "board_updated", revision=1, change_summary="ok")
        )

    def reply(after):
        if failure == "outage":
            raise ConnectionRefusedError
        if failure == "http_500":
            return (500, {"detail": "boom"})
        if failure == "invalid_json":
            return b'{"events":[broken]}'
        if failure == "json_nan":
            return b'{"events":[],"next_after":NaN,"has_more":false}'
        if failure == "oversized_page":
            return b" " * (neenmachine._MAX_FEED_PAGE_BYTES + 1)
        page = _paged([make_row(after + 1), make_row(after + 2)])(after)
        target = page["events"][1]
        if failure == "extra_envelope_key":
            page["unexpected"] = True
        elif failure == "bad_cursor":
            page["next_after"] += 1
        elif failure == "bad_has_more":
            page["has_more"] = True
        elif failure == "repeated_id":
            target["id"] = after + 1
            page["next_after"] = after + 1
        elif failure == "bool_id":
            target["id"] = True
            page["next_after"] = 1
        elif failure == "title_alias":
            target["title"] = target.pop("event_title")
        elif failure == "extra_event_key":
            target["url"] = "/pages/bad"
        elif failure == "bad_kind":
            target["kind"] = (
                "board_created" if producer == "pages" else "page_published"
            )
        elif failure == "bad_object_id":
            target["object_id"] = "A" * 32
        elif failure == "bad_event_title_bytes":
            target["event_title"] = "🙂" * 501
        elif failure == "bad_event_title_control":
            target["event_title"] = "bad\x00title"
        elif failure == "string_author":
            target["author"] = "Ada"
        elif failure == "null_author_name":
            target["author"] = {"name": None, "login": None}
        elif failure == "missing_author_login_key":
            target["author"] = {"name": "Ada"}
        elif failure == "overlong_author_login":
            target["author"] = {"name": "Ada", "login": "a" * 321}
        elif failure == "nonprintable_author":
            target["author"] = {"name": "Ada\nLovelace", "login": None}
        elif failure == "bad_occurred_at":
            target["occurred_at"] = "2026-12-01T06:30:00Z"
        elif failure == "extra_metadata_key":
            target["metadata"]["extra"] = 1
        elif failure == "bad_metadata_value":
            if producer == "pages":
                target["metadata"]["version"] = True
            else:
                target["kind"] = "board_created"
                target["metadata"] = {"revision": 1, "object_title": "bad"}
        return page

    other_page = _paged([_page_row(21)])
    other_board = _paged([_board_row(31)])
    producer_feeds(
        tasks=_paged([_task_row(11)]),
        pages=reply if producer == "pages" else other_page,
        boards=reply if producer == "boards" else other_board,
    )
    events, after, errors = _poll_feeds(tasks=10, pages=20, boards=30)

    if producer == "pages":
        assert after == {"tasks": 11, "pages": 20, "boards": 31}
        assert not any(e.kind in neenmachine.PAGE_KINDS for e in events)
        assert any(e.external_id == "board_event:31" for e in events)
        assert any(e.external_id == "task_event:11" for e in events)
        assert errors == ["skipping pages activity: could not read pages events"]
    else:
        assert after == {"tasks": 11, "pages": 21, "boards": 30}
        assert not any(e.kind in neenmachine.BOARD_KINDS for e in events)
        assert any(e.external_id == "page_event:21" for e in events)
        assert any(e.external_id == "task_event:11" for e in events)
        assert errors == ["skipping board activity: could not read board events"]
