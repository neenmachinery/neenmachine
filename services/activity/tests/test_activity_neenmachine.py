import io
import json
from contextlib import closing

import pytest
from nm_svc_activity import neenmachine, store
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
    with closing(store.open_db()) as db, db:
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
            response = io.BytesIO(json.dumps({"items": self.items}).encode())
            response.status = 200
            return response

        def close(self):
            pass

    monkeypatch.setattr(neenmachine.http.client, "HTTPConnection", Connection)
    # The first run takes only the newest page and does not backfill history.
    assert len(neenmachine._poll_artifacts()) == 50
    with closing(store.open_db()) as db, db:
        store.upsert_events(db, _artifact_events({"items": files[-1:]}, "/artifacts"))

    events = neenmachine._poll_artifacts()
    with closing(store.open_db()) as db, db:
        store.upsert_events(db, events)
    stored = store.external_ids("neenmachine", "artifact_uploaded", 1000)
    assert len(stored) == len(set(stored)) == 401

    # The next poll sees nothing new and adds no duplicates.
    events = neenmachine._poll_artifacts()
    with closing(store.open_db()) as db, db:
        store.upsert_events(db, events)
    assert len(store.external_ids("neenmachine", "artifact_uploaded", 1000)) == 401
