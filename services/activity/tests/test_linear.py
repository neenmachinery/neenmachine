import io
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from nm_svc_activity import linear

_FAKE_KEY = "fixture-placeholder-not-a-credential"
_NOW = "2026-12-01T11:02:00Z"


@pytest.fixture
def responses(monkeypatch):
    data = json.loads(
        (Path(__file__).parent / "fixtures/linear_activity.json").read_text()
    )
    calls = []

    class FixtureConnection:
        def __init__(self, host, *, timeout):
            assert host == "api.linear.app" and 0 < timeout <= 15

        def request(self, method, path, body, headers):
            assert method == "POST" and path == "/graphql"
            assert headers["Authorization"] == _FAKE_KEY
            request = json.loads(body)
            operation = (
                request["query"]
                .split()[1]
                .split("(")[0]
                .removeprefix("Activity")
                .lower()
            )
            assert request["query"].lstrip().startswith("query ")
            calls.append((operation, request["variables"]))

        def getresponse(self):
            response = io.BytesIO(json.dumps(data[calls[-1][0]]).encode())
            response.status = 200
            return response

        def close(self):
            pass

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=UTC):
            return cls.fromisoformat(_NOW).astimezone(tz)

    monkeypatch.setattr(linear, "HTTPSConnection", FixtureConnection)
    monkeypatch.setattr(linear, "datetime", FixedClock)
    monkeypatch.setenv("LINEAR_API_KEY", _FAKE_KEY)
    return data, calls


def test_poll_maps_viewer_activity_and_replays_stable_ids(responses):
    data, calls = responses
    events, cursor = linear.poll(None)
    assert [(event["kind"], event["title"]) for event in events] == [
        ("issue_assigned", "assigned to Sam Example ENG-12 Fix login"),
        ("issue_closed", "closed ENG-12 Fix login"),
        ("issue_state", "changed state to In Progress on ENG-12 Fix login"),
        ("issue_closed", "closed ENG-12 Fix login"),
        ("issue_assigned", "assigned to Alex Example ENG-12 Fix login"),
        ("issue_created", "created ENG-13 Fix signout"),
        ("issue_assigned", "assigned to Alex Example ENG-13 Fix signout"),
        ("comment", "commented on ENG-12 Fix login"),
    ]
    assert events[3]["occurred_at"] == "2026-12-01T10:50:00Z"
    assert events[1]["actor"] is None
    assert events[-1] == {
        "source": "linear",
        "kind": "comment",
        "title": "commented on ENG-12 Fix login",
        "url": "https://linear.app/example/issue/ENG-12/fix-login#comment-494631e0-4b3f-4bdb-beac-d67262f24397",
        "scope": "ENG",
        "actor": "Alex Example",
        "occurred_at": "2026-12-01T10:51:23Z",
        "external_id": "comment:494631e0-4b3f-4bdb-beac-d67262f24397",
        "extra": {},
    }
    assert len({event["external_id"] for event in events}) == len(events)
    assert calls[1][1]["window"] == {"gte": "2026-11-30T11:02:00Z", "lt": _NOW}
    assert calls[2][1]["viewer"] == data["viewer"]["data"]["viewer"]["id"]

    replay, _ = linear.poll(cursor)
    assert calls[4][1]["window"] == {"gte": "2026-12-01T10:57:00Z", "lt": _NOW}
    assert {event["external_id"] for event in replay} == {
        events[0]["external_id"],
        events[-1]["external_id"],
    }


def test_poll_resumes_at_page_limit_without_advancing_window(responses, monkeypatch):
    data, calls = responses
    monkeypatch.setattr(linear, "_PAGE_LIMIT", 1)
    data["issues"]["data"]["issues"]["pageInfo"] = {
        "hasNextPage": True,
        "endCursor": "opaque-issues",
    }
    _, cursor = linear.poll(None)

    data["issues"]["data"]["issues"] = {
        "nodes": [],
        "pageInfo": {"hasNextPage": False, "endCursor": None},
    }
    events, cursor = linear.poll(cursor)
    assert events == []
    assert calls[1][1]["window"] == calls[4][1]["window"]
    assert calls[4][1]["after"] == "opaque-issues"
    assert [operation for operation, _ in calls] == [
        "viewer",
        "issues",
        "comments",
        "viewer",
        "issues",
    ]
    assert json.loads(cursor) == ["2026-12-01T10:57:00Z", None, {}]


def test_state_changes_on_former_assignment_use_history_pages(responses):
    data, calls = responses
    issue = data["issues"]["data"]["issues"]["nodes"][0]
    issue["creator"] = issue["assignee"]
    history = issue["history"]["nodes"]
    issue["history"] = {
        "nodes": history[:1],
        "pageInfo": {"hasNextPage": True, "endCursor": "opaque-history"},
    }
    data["history"] = {
        "data": {
            "issue": {
                "history": {
                    "nodes": history[1:],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }
            }
        }
    }
    events, _ = linear.poll(None)
    assert [event["kind"] for event in events if "ENG-12" in event["title"]] == [
        "issue_assigned",
        "issue_closed",
        "issue_state",
        "issue_closed",
        "issue_assigned",
        "comment",
    ]
    assert calls[2] == ("history", {"issue": issue["id"], "after": "opaque-history"})


def test_missing_key_is_not_configured(monkeypatch):
    monkeypatch.delenv("LINEAR_API_KEY", raising=False)

    def unexpected_connection(*args, **kwargs):
        pytest.fail("missing key must not open a connection")

    monkeypatch.setattr(linear, "HTTPSConnection", unexpected_connection)
    with pytest.raises(linear.NotConfigured):
        linear.poll(None)


def test_graphql_error_does_not_expose_key(responses, caplog):
    data, _ = responses
    data["issues"]["errors"] = [{"message": f"Invalid authorization: {_FAKE_KEY}"}]
    with pytest.raises(RuntimeError, match="Linear GraphQL query failed") as failure:
        linear.poll(None)
    assert _FAKE_KEY not in str(failure.value)
    assert _FAKE_KEY not in caplog.text
    assert failure.value.__context__ is None
