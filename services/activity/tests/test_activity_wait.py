import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from nm_svc_activity import store
from nm_svc_activity.app import app

EVENTS = "/activity/api/events"
WAIT = "/activity/api/events/wait"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    with closing(TestClient(app)) as client:  # Do not start scheduled pollers.
        yield client


def _ingest(client, n, extra=None):
    response = client.post(
        EVENTS,
        json={
            "source": "schedule",
            "kind": "morning-brief",
            "title": f"brief {n}",
            "occurred_at": "2026-12-17T08:00:00-05:00",
            "external_id": f"brief:{n}",
            "extra": extra or {},
        },
    )
    assert response.status_code == 200
    return response.json()["id"]


def _wait(client, **params):
    response = client.get(WAIT, params={"timeout": 0, **params})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def test_history_and_match_text_forms(client):
    ids = [
        _ingest(client, 1, {"number": 541, "merged": True, "note": None}),
        _ingest(client, 2, {"number": 542, "merged": False, "note": "x"}),
        _ingest(client, 3, {}),
    ]
    assert [e["id"] for e in _wait(client, after=0)["events"]] == ids

    def matched(*match):
        return [e["id"] for e in _wait(client, after=0, match=list(match))["events"]]

    assert matched("number=541") == [ids[0]]
    assert matched("merged=true") == [ids[0]]
    assert matched("merged=false", "note=x") == [ids[1]]
    assert matched("note=null") == [ids[0]]
    assert matched("number=541", "merged=false") == []
    found = _wait(client, after=0, match="number=541")
    assert found["events"][0]["extra"] == {"number": 541, "merged": True, "note": None}
    assert (found["cursor"], found["timed_out"]) == (str(ids[0]), False)
    assert client.get(WAIT, params={"after": 0, "kind": "nope"}).status_code == 400


def test_missing_key_never_matches_and_timeout_returns_head(client):
    head = _ingest(client, 1, {"number": 1})
    result = _wait(client, after=0, match="missing=null", timeout=0.2)
    assert result == {
        "events": [],
        "cursor": str(head),
        "timed_out": True,
        "reset_required": False,
    }


def test_blocks_then_wakes_on_ingest(client):
    head = _ingest(client, 1)
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(client.get, WAIT, params={"after": head, "timeout": 30})
        time.sleep(0.5)
        assert not waiting.done()
        new = _ingest(client, 2)
        woke = time.monotonic()
        result = waiting.result(timeout=10).json()
        elapsed = time.monotonic() - woke
    assert [e["id"] for e in result["events"]] == [new]
    assert elapsed < 1, f"woke {elapsed:.2f}s after the ingest"


def test_latest_and_reset_required(client):
    head = _ingest(client, 1)
    latest = _wait(client, after="latest")
    assert (latest["events"], latest["cursor"]) == ([], str(head))
    restored = _wait(client, after=head + 10, timeout=30)
    assert restored["reset_required"] is True
    assert restored["cursor"] == str(head)


def test_scan_budget_returns_early(client, monkeypatch):
    monkeypatch.setattr(store, "SCAN_BUDGET", 2)
    ids = [_ingest(client, n) for n in range(5)]
    result = _wait(client, after=0, match="number=1", timeout=30)
    assert result["cursor"] == str(ids[1])
    assert (result["events"], result["timed_out"]) == ([], False)
