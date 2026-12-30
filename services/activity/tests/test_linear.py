import io
import json
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import pytest
from nm_core import accounts
from nm_core.db import connect
from nm_core.errors import SafeError
from nm_svc_activity import linear, runner, store
from nm_svc_activity.model import NotConfigured

_FAKE_KEY = "fixture-placeholder-not-a-credential"
_NOW = "2026-12-01T11:02:00Z"


@pytest.fixture
def responses(monkeypatch, linear_broker):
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
            operation, variables = calls[-1]
            payload = data[operation]
            if callable(payload):
                payload = payload(variables)
            response = io.BytesIO(json.dumps(payload).encode())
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
    monkeypatch.setattr(linear, "_resume", {})
    linear_broker({"example": _FAKE_KEY})
    return data, calls


def test_poll_maps_every_team_change_and_replays_stable_ids(responses):
    _data, calls = responses
    events, cursor = linear.poll(None)
    assert [(event.kind, event.title) for event in events] == [
        ("issue_assigned", "assigned to Sam Example ENG-12 Fix login"),
        ("issue_closed", "closed ENG-12 Fix login"),
        ("issue_state", "changed state to In Progress on ENG-12 Fix login"),
        ("issue_closed", "closed ENG-12 Fix login"),
        ("issue_assigned", "assigned to Alex Example ENG-12 Fix login"),
        ("issue_assigned", "assigned to Sam Example ENG-13 Fix signout"),
        ("issue_created", "created ENG-13 Fix signout"),
        # Closed by someone else on an issue nobody here touched: every team counts.
        ("issue_closed", "closed ENG-14 Fix footer"),
        ("issue_assigned", "assigned to Sam Example ENG-14 Fix footer"),
        ("comment", "commented on ENG-12 Fix login"),
    ]
    assert events[3].occurred_at == "2026-12-01T10:50:00.000000Z"
    assert events[1].actor is None
    assert asdict(events[-1]) == {
        "source": "linear",
        "kind": "comment",
        "title": "commented on ENG-12 Fix login",
        "url": "https://linear.app/example/issue/ENG-12/fix-login#comment-494631e0-4b3f-4bdb-beac-d67262f24397",
        "scope": "ENG",
        "actor": "Alex Example",
        "occurred_at": "2026-12-01T10:51:23.000000Z",
        "external_id": "comment:494631e0-4b3f-4bdb-beac-d67262f24397",
        "extra": {
            "identifier": "ENG-12",
            "comment_id": "494631e0-4b3f-4bdb-beac-d67262f24397",
        },
    }
    assert events[2].extra == {
        "identifier": "ENG-12",
        "team": "ENG",
        "state": "In Progress",
        "state_type": "started",
        "issue_id": "db9277bb-ef78-4911-be66-41784f0bd1d3",
    }
    assert events[0].extra == {
        "identifier": "ENG-12",
        "team": "ENG",
        "assignee": "Sam Example",
    }
    assert len({event.external_id for event in events}) == len(events)
    assert [operation for operation, _ in calls] == ["issues", "comments"]
    assert calls[0][1] == {
        "after": None,
        "window": {"gte": "2026-11-30T11:02:00Z"},
        "until": cursor,
    }
    assert cursor == _NOW
    assert "viewer" not in json.dumps(calls), "no 'involving me' filter is sent"

    replay, _ = linear.poll(cursor)
    assert calls[2][1]["window"] == {"gte": "2026-12-01T10:57:00Z"}
    assert {event.external_id for event in replay} == {
        events[0].external_id,
        events[-1].external_id,
    }


def test_issue_updated_past_watermark_keeps_earlier_transition(responses):
    data, calls = responses
    moving, first, _ = data["issues"]["data"]["issues"]["nodes"]
    moving["updatedAt"] = "2026-12-01T11:00:00Z"

    def issues(variables):
        if variables["after"] is None:
            nodes, after = [first], "opaque-issues"
            moving["updatedAt"] = "2026-12-01T11:03:00Z"
        else:
            assert variables["after"] == "opaque-issues"
            window = variables["window"]
            nodes = (
                [moving]
                if window["gte"] <= moving["updatedAt"] < window.get("lt", "9999")
                else []
            )
            after = None
        return {
            "data": {
                "issues": {
                    "nodes": nodes,
                    "pageInfo": {"hasNextPage": after is not None, "endCursor": after},
                }
            }
        }

    data["issues"] = issues
    events, cursor = linear.poll(None)
    assert any(
        event.external_id == "state:83ce4147-cd72-42ef-bab7-ec5e108b7802"
        for event in events
    ), "an edit beyond the watermark must not hide the earlier closure"
    assert cursor == _NOW
    assert [operation for operation, _ in calls] == ["issues", "issues", "comments"]


def test_assignment_and_unassignment_between_polls(responses):
    data, _calls = responses
    issue = data["issues"]["data"]["issues"]["nodes"][0]
    issue["creator"] = issue["assignee"]
    issue["assignee"] = None
    unassignment, *_, assignment = issue["history"]["nodes"]
    unassignment.update(toAssigneeId=None, toAssignee=None)
    assignment["createdAt"] = "2026-12-01T10:59:00Z"
    issue["history"]["nodes"] = [unassignment, assignment]
    expected = [f"assignee:{unassignment['id']}", f"assignee:{assignment['id']}"]

    def assignment_ids(events):
        return [
            event.external_id
            for event in events
            if event.kind == "issue_assigned" and "ENG-12" in event.title
        ]

    events, cursor = linear.poll("2026-12-01T10:57:00Z")
    assert assignment_ids(events) == expected, "both changes, whoever is involved"
    replay, _ = linear.poll(cursor)
    assert assignment_ids(replay) == expected


def test_creation_history_prevents_duplicate_initial_assignment(responses):
    events, _ = linear.poll(None)
    assert [
        event.external_id
        for event in events
        if event.kind == "issue_assigned" and "ENG-13" in event.title
    ] == ["assignee:83ce4147-cd72-42ef-bab7-ec5e108b7807"], (
        "the issue has one initial assignment, represented by its history record"
    )


def test_poll_returns_partial_results_at_page_limit(responses, monkeypatch):
    data, calls = responses
    monkeypatch.setattr(linear, "_PAGE_LIMIT", 1)
    data["issues"]["data"]["issues"]["pageInfo"] = {
        "hasNextPage": True,
        "endCursor": "opaque-issues",
    }
    events, cursor = linear.poll(None)
    # Cut off: the cursor stays at the window start (plus the overlap) to resume.
    assert len(events) == 9 and cursor == "2026-11-30T11:07:00Z"
    assert [operation for operation, _ in calls] == ["issues"]
    data["issues"]["data"]["issues"]["pageInfo"] = {
        "hasNextPage": False,
        "endCursor": None,
    }
    _, cursor = linear.poll(cursor)
    assert calls[1] == (
        "issues",
        {
            "after": "opaque-issues",
            "window": {"gte": "2026-11-30T11:02:00Z"},
            "until": _NOW,
        },
    ), "the next poll resumes at the next page of the same window"
    assert cursor == _NOW


def test_resumed_poll_skips_the_issues_already_handled_on_its_page(
    responses, monkeypatch
):
    """The request budget runs out inside a page (at the second issue's history): the
    next poll reads the same page again but starts at that issue, never the first."""
    data, calls = responses
    issues = data["issues"]["data"]["issues"]["nodes"]
    rest = {}
    for issue in issues[:2]:
        history = issue["history"]["nodes"]
        rest[issue["id"]] = history[1:]
        issue["history"] = {
            "nodes": history[:1],
            "pageInfo": {"hasNextPage": True, "endCursor": "opaque-history"},
        }
    data["history"] = lambda variables: {
        "data": {
            "issue": {
                "history": {
                    "nodes": rest[variables["issue"]],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }
            }
        }
    }
    # Two requests per phase: the issues page and the first issue's history page.
    monkeypatch.setattr(linear, "_REQUEST_LIMIT", 2)
    _, cursor = linear.poll(None)
    first = len(calls)
    resumed, _ = linear.poll(cursor)
    histories = [
        variables["issue"] for operation, variables in calls if operation == "history"
    ]
    assert histories == [issues[0]["id"], issues[1]["id"]], (
        "the first issue's history is read once, the second's after the resume"
    )
    assert calls[first][0] == "issues"
    resumed = [event.title for event in resumed if event.kind != "comment"]
    assert not [title for title in resumed if "ENG-12" in title], (
        "the resumed poll does not handle the first issue again"
    )
    assert [title for title in resumed if "ENG-13" in title]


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
    assert [event.kind for event in events if "ENG-12" in event.title] == [
        "issue_assigned",
        "issue_closed",
        "issue_state",
        "issue_closed",
        "issue_assigned",
        "comment",
    ]
    assert calls[1] == ("history", {"issue": issue["id"], "after": "opaque-history"})


def test_busy_workspace_resumes_cut_off_polls_until_everything_is_stored(
    responses, monkeypatch, tmp_path, caplog
):
    """More changed issues than one poll's request budget: a cut-off poll keeps the
    stored cursor and the next poll goes on where it stopped, so after enough polls
    every issue change and comment is stored, comments included."""
    data, calls = responses
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    old_cursor = "2026-12-01T10:57:00Z"
    with closing(connect("activity")) as db, db:
        db.execute(
            "UPDATE source_state SET cursor = ? WHERE name = 'linear'", (old_cursor,)
        )
    issues = data["issues"]["data"]["issues"]["nodes"]
    for issue in issues:
        issue["createdAt"] = "2026-12-01T10:58:00Z"
        for change in issue["history"]["nodes"]:
            change["createdAt"] = "2026-12-01T10:59:00Z"
    history = issues[0]["history"]
    issues[0]["history"] = {
        "nodes": history["nodes"][:1],
        "pageInfo": {"hasNextPage": True, "endCursor": "opaque-history"},
    }
    data["history"] = {"data": {"issue": {"history": history}}}
    comment = data["comments"]["data"]["comments"]["nodes"][0]
    comments = [comment, {**comment, "id": "second-comment", "url": comment["url"]}]

    def pages(name, nodes):
        def page(variables):
            index = 0 if variables["after"] is None else int(variables["after"])
            more = index + 1 < len(nodes)
            return {
                "data": {
                    name: {
                        "nodes": [nodes[index]],
                        "pageInfo": {
                            "hasNextPage": more,
                            "endCursor": str(index + 1) if more else None,
                        },
                    }
                }
            }

        return page

    data["issues"] = pages("issues", issues)
    data["comments"] = pages("comments", comments)
    # One issue per page; two requests per phase: the first poll spends both on the
    # first issue and its history page, so the issues phase is cut off.
    monkeypatch.setattr(linear, "_REQUEST_LIMIT", 2)
    monkeypatch.setattr(runner.detail, "warm", lambda *args: None)

    def stored():
        with closing(connect("activity")) as db:
            cursor, status = db.execute(
                "SELECT cursor, status FROM source_state WHERE name = 'linear'"
            ).fetchone()
            ids = {row[0] for row in db.execute("SELECT external_id FROM events")}
        return cursor, status, ids

    runner.poll_linear()
    cursor, status, ids = stored()
    assert (cursor, status) == (old_cursor, "ok"), "a cut-off poll keeps the cursor"
    for _ in range(5):
        if cursor == _NOW:
            break
        runner.poll_linear()
        cursor, status, ids = stored()
    expected = {f"comment:{comment['id']}", "comment:second-comment"}
    expected |= {f"created:{issue['id']}" for issue in issues}
    for change in history["nodes"] + [
        change for issue in issues[1:] for change in issue["history"]["nodes"]
    ]:
        if change["toStateId"]:
            expected.add(f"state:{change['id']}")
    assert expected <= ids, f"never stored: {sorted(expected - ids)}"
    assert cursor == _NOW, "the cursor moves once the window is read to the end"
    assert any("Linear poll cut off" in record.message for record in caplog.records)
    # Resumed polls reuse the first window; the next window starts at its end.
    windows = {
        json.dumps(variables["window"])
        for _, variables in calls
        if "window" in variables
    }
    assert windows == {json.dumps({"gte": "2026-12-01T10:52:00Z"})}
    calls.clear()
    runner.poll_linear()
    assert calls[0][1]["window"] == {"gte": "2026-12-01T10:57:00Z"}


def test_poll_takes_each_workspace_key_from_the_broker(responses, linear_broker):
    _, calls = responses
    linear.poll(None)
    # Every Linear request carried the key the broker granted (FixtureConnection checks
    # the Authorization header); the key came from one token call per workspace.
    assert calls
    requests = linear_broker.started[0].requests
    assert requests == [
        ("GET", "/v1/connections", None),
        (
            "POST",
            "/v1/token",
            {
                "client": "activity",
                "provider": "linear",
                "purpose": "read",
                "account": "example",
            },
        ),
    ]
    linear.poll(None)
    assert len(requests) == 3, "the token is cached; only the workspace list repeats"


def test_missing_key_is_not_configured(monkeypatch, linear_broker):
    linear_broker({})

    def unexpected_connection(*args, **kwargs):
        pytest.fail("missing key must not open a connection")

    monkeypatch.setattr(linear, "HTTPSConnection", unexpected_connection)
    with pytest.raises(NotConfigured):
        linear.poll(None)


def test_broker_down_fails_closed_without_a_linear_request(monkeypatch):
    def unexpected_connection(*args, **kwargs):
        pytest.fail("no broker must not open a Linear connection")

    monkeypatch.setattr(linear, "HTTPSConnection", unexpected_connection)
    with pytest.raises(RuntimeError, match="Linear account unavailable"):
        linear.poll(None)


def test_graphql_error_does_not_expose_key(responses, caplog):
    data, _ = responses
    data["issues"]["errors"] = [{"message": f"Invalid authorization: {_FAKE_KEY}"}]
    with pytest.raises(RuntimeError, match="Linear GraphQL query failed") as failure:
        linear.poll(None)
    assert _FAKE_KEY not in str(failure.value)
    assert _FAKE_KEY not in caplog.text
    assert failure.value.__context__ is None


def test_failed_linear_poll_keeps_cursor_and_stored_events(
    responses, monkeypatch, tmp_path
):
    data, _ = responses
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(runner.detail, "warm", lambda *args: None)
    store.initialize()
    runner.poll_linear()
    runner.poll_linear()
    before = store.list_events(
        source="linear", kinds=set(), q=None, before=None, limit=50
    )
    assert len(before["events"]) == 10

    class LaterClock(datetime):
        @classmethod
        def now(cls, tz=UTC):
            return cls.fromisoformat("2026-12-01T11:07:00Z").astimezone(tz)

    monkeypatch.setattr(linear, "datetime", LaterClock)
    data["comments"]["data"]["comments"]["pageInfo"] = {
        "hasNextPage": True,
        "endCursor": None,
    }
    with pytest.raises(SafeError, match="^linear poll failed$"):
        runner.poll_linear()
    assert (
        store.list_events(source="linear", kinds=set(), q=None, before=None, limit=50)
        == before
    )
    with closing(connect("activity")) as db:
        state = db.execute(
            "SELECT cursor, status FROM source_state WHERE name = 'linear'"
        ).fetchone()
    assert tuple(state) == (_NOW, "failed")


def test_one_failing_workspace_neither_fails_the_poll_nor_drops_other_keys(
    monkeypatch, linear_broker
):
    linear_broker({"alpha": "lin_api_alpha_fixture", "beta": "lin_api_beta_fixture"})
    cursor, later = "2026-12-01T00:00:00.000Z", "2026-12-01T00:05:00.000Z"

    def poll_workspace(since, key, resume):
        assert since == cursor and resume is None
        if key == "lin_api_alpha_fixture":
            raise linear.Unavailable("Linear rate limit reached or API key rejected")
        return ["beta-event"], later, None

    monkeypatch.setattr(linear, "_poll_workspace", poll_workspace)
    try:
        result = linear.poll(cursor)
    except RuntimeError as exc:
        result = exc
    # Beta's events arrive; the cursor stays at alpha's start so alpha loses nothing.
    assert result == (["beta-event"], cursor), "one workspace failed the whole poll"
    assert accounts.cached_tokens() == ("lin_api_beta_fixture",), (
        "only the rejected workspace's key is forgotten"
    )

    def every_workspace_fails(since, key, resume):
        raise RuntimeError("Linear poll failed")

    monkeypatch.setattr(linear, "_poll_workspace", every_workspace_fails)
    with pytest.raises(RuntimeError, match="Linear poll failed"):
        linear.poll(cursor)


def test_a_changed_workspace_set_drops_cached_keys(monkeypatch, linear_broker):
    broker = linear_broker({"alpha": "lin_api_alpha_fixture"})
    monkeypatch.setattr(linear, "_listed", ())
    assert linear._workspaces() == ["alpha"]
    assert linear.key("alpha") == "lin_api_alpha_fixture"
    assert linear._workspaces() == ["alpha"]
    assert accounts.cached_tokens() == ("lin_api_alpha_fixture",)
    # Disconnected in /accounts: the key cached without expiry is not used again.
    broker.keys.clear()
    with pytest.raises(NotConfigured):
        linear._workspaces()
    assert accounts.cached_tokens() == ()
