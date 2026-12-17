import asyncio
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import httpx2
import pytest
from fastapi.testclient import TestClient
from nm_core import detail_limits, github
from nm_core.config import log_dir
from nm_core.db import connect
from nm_svc_activity import detail, detail_http, linear, runner, store
from nm_svc_activity.app import app
from nm_svc_activity.model import Event

_BASE = "/activity/api/events"
_REPO = "example/project"
_GH = f"https://github.com/{_REPO}"
_LINEAR = "https://linear.app/example/issue/ENG-12/fix-the-preview"
_AT = "2026-12-01T03:00:00Z"
_REAL_GITHUB_GET = github._get


def _fixture(name):
    return json.loads(
        (Path(__file__).parent / "fixtures" / f"{name}-detail.json").read_text()
    )


@pytest.fixture
def request_detail(tmp_path, monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("unexpected upstream call")

    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_GITHUB_REPOS", _REPO)
    monkeypatch.setenv("LINEAR_API_KEY", "")
    monkeypatch.setattr(github, "_get", no_network)
    _stub_http(monkeypatch, no_network)
    monkeypatch.setattr(detail, "_cache", {})
    # Tests opt in to the once-per-process warm of stored settled events.
    monkeypatch.setattr(runner, "_settled_warmed", True, raising=False)
    store.initialize()
    with closing(TestClient(app)) as client:

        def request(
            source=None,
            kind=None,
            url=None,
            *,
            scope=_REPO,
            title="summary",
            external_id=None,
        ):
            if source is not None:
                with closing(connect("activity")) as db, db:
                    event_id = db.execute("SELECT count(*) + 1 FROM events").fetchone()[
                        0
                    ]
                    store.upsert_events(
                        db,
                        [
                            Event(
                                source,
                                kind,
                                title,
                                url,
                                scope,
                                "example",
                                _AT,
                                external_id or str(event_id),
                                {},
                            )
                        ],
                    )
            else:
                event_id = 999
            return client.get(f"{_BASE}/{event_id}/detail")

        yield request


def _stub_http(monkeypatch, handle):
    monkeypatch.setattr(
        detail_http,
        "client",
        lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
    )


def _json_reply(status, obj):
    return httpx2.Response(status, stream=httpx2.ByteStream(json.dumps(obj).encode()))


def _github_responses(monkeypatch, responses):
    def get(path, accept=None, environ=None, *, deadline=None):
        return responses[path.removeprefix(f"repos/{_REPO}/")]

    monkeypatch.setattr(github, "_get", get)


def test_pr_files_and_caps(request_detail, monkeypatch):
    fixture = _fixture("github")
    monkeypatch.setenv("GH_TOKEN", "fake-credential")
    pr = fixture["pull"]
    pr["body"] += "\nfake-credential\n" + "é" * 32768
    file, binary = fixture["files"]
    binary.update(status="renamed", previous_filename="old-icon.png")
    file["patch"] *= 110
    files = [file, binary, *[{**file, "filename": f"{i}.ts"} for i in range(19)]]
    links = b'<https://api.github.com/example?per_page=1&page=2>; rel="next", <https://api.github.com/example?per_page=1&page=12>; rel="last"'
    _github_responses(
        monkeypatch,
        {
            "pulls/9": (pr, {}),
            "pulls/9/files?per_page=21": (files, {}),
            "pulls/9/reviews?per_page=1": ([fixture["review"]], {b"link": links}),
            "pulls/9/reviews?per_page=20": ([fixture["review"]], {}),
            f"commits/{'a' * 40}/check-runs?per_page=100": (
                {"check_runs": [], "total_count": 0},
                {},
            ),
        },
    )
    response = request_detail("github", "pr_merged", f"{_GH}/pull/9")
    assert response.status_code == 200
    result = response.json()
    detail = result["detail"]
    assert result["event"]["kind"] == "pr_merged" and result["error"] is None
    assert detail["type"] == "github_pr" and detail["context"]["url"] == f"{_GH}/pull/9"
    assert detail["author"] == "octocat" and (detail["head"], detail["base"]) == (
        "preview",
        "main",
    )
    assert detail["labels"] == ["bug"] and detail["merged_at"] == _AT
    assert detail["state"] == "merged"
    assert detail["reviews"]["total"] == 12 and detail["reviews"]["approved"] == 1
    assert detail["checks"]["total"] == 0 and detail["conversation"]["items"] == []
    assert detail["body"].startswith("## Preview\n<em>Raw text</em>\n[redacted]\n")
    assert detail["body"] == pr["body"].replace("fake-credential", "[redacted]")
    assert len(detail["files"]) == 20 and detail["files_truncated"]
    assert detail["files"][0] == {
        "filename": "preview.ts",
        "status": "modified",
        "additions": 1,
        "deletions": 1,
        "patch": "@@ -1 +1 @@\n-old\n+new\n" * 100,
        "patch_truncated": True,
    }
    assert (
        detail["files"][1]["patch"] is None
        and not detail["files"][1]["patch_truncated"]
        and detail["files"][1]["previous_filename"] == "old-icon.png"
    )


def test_github_push_commits(request_detail, monkeypatch):
    data = _fixture("github")["compare"]
    first, second = data["commits"]
    refs = f"{'a' * 40}...{second['sha']}"
    data["commits"] += [second] * 20
    _github_responses(monkeypatch, {f"compare/{refs}?per_page=20": (data, {})})
    response = request_detail("github", "push", f"{_GH}/compare/{refs}")
    assert response.status_code == 200
    detail = response.json()["detail"]
    assert detail["type"] == "github_push"
    assert len(detail["commits"]) == 20 and detail["commits_truncated"]
    assert detail["commits"][0] == {
        "sha": first["sha"],
        "message": "Add a preview",
        "message_truncated": False,
        "author": "octocat",
    }
    assert detail["commits"][1]["author"] == "Example contributor"


def test_linear_issue_with_comments(request_detail, monkeypatch):
    data = _fixture("linear")
    nodes = data["data"]["issue"]["comments"]["nodes"]
    nodes.extend([dict(nodes[-1]) for _ in range(4)])
    for n, node in enumerate(nodes):
        node["id"] = str(n)
    monkeypatch.setenv("LINEAR_API_KEY", "fixture-only-key")

    def handle(request):
        assert (request.method, str(request.url)) == (
            "POST",
            "https://api.linear.app/graphql",
        )
        query = json.loads(request.content)
        assert query["variables"]["issue"] == "ENG-12"
        first = query["variables"]["after"] is None
        assert query["query"].strip().startswith("query ActivityIssueDetail")
        assert (
            "comments(first: 100, after: $after, orderBy: createdAt)" in query["query"]
        )
        page = {
            "nodes": nodes[:3] if first else nodes[3:],
            "pageInfo": {"hasNextPage": first, "endCursor": "next" if first else None},
        }
        return _json_reply(
            200, {"data": {"issue": {**data["data"]["issue"], "comments": page}}}
        )

    _stub_http(monkeypatch, handle)
    response = request_detail(
        "linear", "comment", f"{_LINEAR}#comment-123", scope="ENG"
    )
    assert response.status_code == 200
    detail = response.json()["detail"]
    comments = detail.pop("comments")
    assert len(comments) == 6
    assert detail == {
        "type": "linear_issue",
        "identifier": "ENG-12",
        "title": "Fix the preview",
        "state": "In Progress",
        "assignee": "Example contributor",
        "priority": 2,
        "labels": ["Bug"],
        "project": "App polish",
        "cycle": None,
        "cycle_number": 4,
        "description": "**Steps:** open the list",
        "url": _LINEAR,
    }
    assert len(comments) == 6
    assert comments[0] == {
        "author": "Example contributor",
        "created_at": _AT,
        "body": "I can reproduce this.",
    }
    assert (
        comments[1]["author"] is None
        and comments[1]["body"] == "<em>Untrusted text</em>"
    )


def test_neenmachine_uses_stored_summary(request_detail):
    response = request_detail(
        "neenmachine",
        "disk_low",
        "/",
        scope=None,
        title="data volume has 9.2% free space",
    )
    assert response.status_code == 200
    assert response.json()["detail"] == {
        "type": "neenmachine",
        "revision": None,
        "run_error": None,
        "service": None,
        "disk_free_pct": 9.2,
        "artifact_id": None,
    }


def test_artifact_event_carries_the_stored_artifact_id(request_detail):
    artifact_id = "0123456789abcdef0123456789abcdef"
    response = request_detail(
        "neenmachine",
        "artifact_uploaded",
        "/artifacts/ignored",
        scope="artifacts",
        title="uploaded notes.md",
        external_id=f"artifact_uploaded:{artifact_id}",
    )
    assert response.status_code == 200
    assert response.json()["detail"]["artifact_id"] == artifact_id


def test_unknown_event(request_detail):
    response = request_detail()
    assert response.status_code == 404
    assert response.json() == {
        "event": None,
        "detail": None,
        "error": "Activity event not found",
    }


def test_upstream_errors_keep_the_event(request_detail, monkeypatch):
    def failed(path, accept=None, environ=None, *, deadline=None):
        raise github.GitHubError(
            "http", "upstream body with fake credential", status=404
        )

    monkeypatch.setattr(github, "_get", failed)
    response = request_detail("github", "issue_opened", f"{_GH}/issues/7")
    assert response.status_code == 404
    payload = response.json()
    assert payload == {
        "event": payload["event"],
        "detail": None,
        "error": "GitHub parent unavailable",
    }
    assert payload["event"]["id"] == 1 and "fake credential" not in response.text
    response = request_detail("linear", "issue_created", _LINEAR, scope="ENG")
    assert response.status_code == 503
    assert (
        response.json()["event"]["id"] == 2
        and response.json()["error"] == "Linear is not configured"
    )
    monkeypatch.setenv("NM_GITHUB_REPOS", "different/project")
    response = request_detail("github", "issue_opened", f"{_GH}/issues/7")
    assert response.status_code == 403
    assert response.json()["event"]["id"] == 3 and response.json()["detail"] is None

    def rejected(path, accept=None, environ=None, *, deadline=None):
        raise github.GitHubError("http", "bad credentials", status=401)

    monkeypatch.setenv("NM_GITHUB_REPOS", _REPO)
    monkeypatch.setattr(github, "_get", rejected)
    response = request_detail("github", "issue_opened", f"{_GH}/issues/7")
    assert response.status_code == 503  # a rejected token fails every request


def test_missing_lookup_data_is_not_an_upstream_error(request_detail):
    response = request_detail("github", "push", _GH)
    assert response.status_code == 200
    payload = response.json()
    assert payload == {"event": payload["event"], "detail": None, "error": None}
    assert payload["event"]["id"] == 1


def test_detail_cache(request_detail, monkeypatch):
    fixture = _fixture("github")
    calls, now, upstream_ok = [], [1000.0], [False]

    def get(path, accept=None, environ=None, *, deadline=None):
        calls.append(path)
        if not upstream_ok[0]:
            raise github.GitHubError("http", "upstream failed", status=500)
        return fixture["compare" if "/compare/" in path else "issue"], {}

    monkeypatch.setattr(github, "_get", get)
    monkeypatch.setattr(detail, "monotonic", lambda: now[0])
    monkeypatch.setattr(detail_limits, "monotonic", lambda: now[0])
    # An open issue can still change, so it gets the short lifetime.
    first = request_detail("github", "issue_opened", f"{_GH}/issues/7")
    url = first.url
    with closing(TestClient(app)) as client:
        # (upstream ok, seconds later, expected status, total upstream calls)
        steps = [
            (True, 0, 200, 2),  # the 502 above was not cached
            # hit: no upstream call even while upstream fails
            (False, detail._CACHE_SECONDS - 1, 200, 2),
            (False, 2, 502, 3),  # expired: refetch, and the error is returned
            (True, 0, 200, 4),  # the error was not cached
            (True, 1, 200, 4),
        ]
        assert first.status_code == 502 and len(calls) == 1
        for ok, later, status, total in steps:
            upstream_ok[0], now[0] = ok, now[0] + later
            response = client.get(url)
            assert (response.status_code, len(calls)) == (status, total)
            if status == 200:
                assert response.json()["detail"]["type"] == "github_parent"
                assert response.json()["event"]["id"] == 1

        # 403 is not cached: once the repo is allowlisted, the next open fetches.
        sha = "b" * 40
        monkeypatch.setenv("NM_GITHUB_REPOS", "different/project")
        other = request_detail("github", "push", f"{_GH}/compare/{'c' * 40}...{sha}")
        assert other.status_code == 403
        monkeypatch.setenv("NM_GITHUB_REPOS", _REPO)
        assert client.get(other.url).status_code == 200 and len(calls) == 5

        # Concurrent misses for one id may fetch twice; every response is complete.
        now[0] += detail._CACHE_SECONDS + 1
        with ThreadPoolExecutor(8) as pool:
            responses = list(pool.map(lambda _: client.get(url), range(8)))
        assert {r.status_code for r in responses} == {200}
        assert all(r.json()["detail"]["body"] for r in responses)
        assert 6 <= len(calls) <= 13


@pytest.mark.parametrize(
    ("kind", "path", "state", "lifetime"),
    [
        # SHA-named commits no longer change, but every PR conversation can.
        ("push", f"compare/{'a' * 40}...{'b' * 40}", None, 24 * 3600),
        ("pr_merged", "pull/9", "closed", detail._CACHE_SECONDS),
        ("pr_closed", "pull/9", "closed", detail._CACHE_SECONDS),
        # The PR state, not the event kind, decides: an opened PR may be merged later.
        ("pr_opened", "pull/9", "open", detail._CACHE_SECONDS),
        ("issue_closed", "issues/7", "closed", detail._CACHE_SECONDS),
    ],
)
def test_detail_cache_lifetime(
    request_detail, monkeypatch, kind, path, state, lifetime
):
    fixture = _fixture("github")
    calls, now = [], [1000.0]

    def get(path, accept=None, environ=None, *, deadline=None):
        calls.append(path)
        path = path.removeprefix(f"repos/{_REPO}/")
        if path.startswith("compare/"):
            return fixture["compare"], {}
        if path.startswith("pulls/9/files"):
            return fixture["files"], {}
        if path.startswith("pulls/9/reviews"):
            return [fixture["review"]], {}
        if "/check-runs?" in path:
            return {"check_runs": [], "total_count": 0}, {}
        return {**fixture["pull" if path == "pulls/9" else "issue"], "state": state}, {}

    monkeypatch.setattr(github, "_get", get)
    monkeypatch.setattr(detail, "monotonic", lambda: now[0])
    monkeypatch.setattr(detail_limits, "monotonic", lambda: now[0])
    first = request_detail("github", kind, f"{_GH}/{path}")
    assert first.status_code == 200
    fetches = len(calls)
    with closing(TestClient(app)) as client:
        now[0] += lifetime - 1
        assert client.get(first.url).status_code == 200 and len(calls) == fetches
        now[0] += 2
        assert client.get(first.url).status_code == 200 and len(calls) == 2 * fetches


def test_detail_cache_drops_expired_entries_on_store(request_detail, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(detail, "monotonic", lambda: now[0])
    monkeypatch.setattr(detail_limits, "monotonic", lambda: now[0])
    _github_responses(
        monkeypatch,
        {
            "issues/7": (_fixture("github")["issue"], {}),
            "issues/8": ({**_fixture("github")["issue"], "number": 8}, {}),
        },
    )
    request_detail("github", "issue_opened", f"{_GH}/issues/7")
    request_detail("github", "issue_opened", f"{_GH}/issues/8")
    assert set(detail._cache) == {1, 2}
    now[0] += detail._CACHE_SECONDS + 1
    request_detail(
        "neenmachine",
        "deploy",
        None,
        scope=None,
        title="deployed neenmachine at abc1234",
    )
    assert set(detail._cache) == {3}


def test_poll_warms_newest_github_details(request_detail, monkeypatch):
    from nm_svc_activity import github as activity_github
    from nm_svc_activity import runner

    calls, upstream_ok, batch = [], [True], []

    def get(path, accept=None, environ=None, *, deadline=None):
        calls.append(path)
        if not upstream_ok[0]:
            raise github.GitHubError(
                "rate_limit", "GitHub rate limit reached", status=403
            )
        return _fixture("github")["compare"], {}

    def push(n, repo=_REPO):
        url = f"https://github.com/{repo}/compare/{'a' * 40}...{n:040x}"
        return Event("github", "push", "pushed", url, repo, "example", _AT, f"p{n}", {})

    monkeypatch.setattr(github, "_get", get)
    monkeypatch.setattr(activity_github, "poll", lambda cursor: (batch, cursor))
    # 21 pushes; the newest is in a repo outside the allowlist.
    batch[:] = [push(n) for n in range(1, 22)] + [push(99, "other/project")]
    runner.poll_github()
    # Bounded to the newest 20: 19 allowlisted fetches, none for the other repo.
    assert len(calls) == 19
    assert not any("other/project" in call for call in calls)
    assert f"{2:040x}" not in "".join(calls) and f"{3:040x}" in "".join(calls)

    # Warm details are first-open cache hits; nothing is fetched again.
    with closing(TestClient(app)) as client:
        assert client.get(f"{_BASE}/21/detail").status_code == 200
    batch[:] = []
    runner.poll_github()
    assert len(calls) == 19

    # An upstream failure stops warming at once and never fails the poll.
    upstream_ok[0] = False
    batch[:] = [push(n) for n in (100, 101, 102)]
    runner.poll_github()
    assert len(calls) == 20
    assert store.list_sources()["sources"][0]["status"] == "ok"


def _poll_github_with(monkeypatch, batch):
    from nm_svc_activity import github as activity_github
    from nm_svc_activity import runner

    monkeypatch.setattr(activity_github, "poll", lambda cursor: (batch, cursor))
    return runner.poll_github


def test_poll_warms_a_late_push(request_detail, monkeypatch):
    calls, batch = [], []

    def get(path, accept=None, environ=None, *, deadline=None):
        calls.append(path)
        return _fixture("github")["compare"], {}

    def push(n, at=_AT):
        url = f"{_GH}/compare/{'a' * 40}...{n:040x}"
        return Event("github", "push", "pushed", url, _REPO, "example", at, f"p{n}", {})

    monkeypatch.setattr(github, "_get", get)
    poll = _poll_github_with(monkeypatch, batch)
    batch[:] = [push(n) for n in range(1, 21)]
    poll()
    assert len(calls) == 20
    # A push stored now with an hours-old time sorts below the newest 20, but is warmed.
    batch[:] = [push(99, "2026-11-30T22:00:00Z")]
    poll()
    assert len(calls) == 21 and f"{99:040x}" in calls[-1]


def test_first_poll_after_start_warms_stored_settled_events(
    request_detail, monkeypatch
):
    calls, batch = [], []

    def get(path, accept=None, environ=None, *, deadline=None):
        calls.append(path)
        return _fixture("github")["compare"], {}

    def push(n, at=_AT):
        url = f"{_GH}/compare/{'a' * 40}...{n:040x}"
        return Event("github", "push", "pushed", url, _REPO, "example", at, f"p{n}", {})

    # Stored before this process started: a late push with an hours-old time, then
    # 20 newer-by-time events, so the push is not among the newest 20.
    with closing(connect("activity")) as db, db:
        store.upsert_events(db, [push(99, "2026-11-30T22:00:00Z")])
        store.upsert_events(db, [push(n) for n in range(1, 21)])
    monkeypatch.setattr(github, "_get", get)
    monkeypatch.setattr(runner, "_settled_warmed", False, raising=False)
    poll = _poll_github_with(monkeypatch, batch)
    poll()
    assert any(f"{99:040x}" in call for call in calls), "late push not warmed"
    assert len(calls) == 21

    # Later polls do not repeat the stored-events warm.
    detail._cache.clear()
    calls.clear()
    poll()
    assert len(calls) == 20 and not any(f"{99:040x}" in call for call in calls)


def test_activity_logs_reach_the_service_log(request_detail):
    with TestClient(app):  # the lifespan configures logging
        detail._LOG.info("activity detail cache evicted an entry")
    lines = (log_dir() / "activity.log").read_text().splitlines()
    record = json.loads(lines[-1])
    assert record["level"] == "INFO"
    assert record["message"] == "activity detail cache evicted an entry"


def test_consecutive_polls_reuse_warm_details(request_detail, monkeypatch):
    calls, now = [], [1000.0]

    def get(path, accept=None, environ=None, *, deadline=None):
        calls.append(path)
        return {
            **_fixture("github")["issue"],
            "number": int(path.rsplit("/", 1)[-1]),
        }, {}

    monkeypatch.setattr(github, "_get", get)
    monkeypatch.setattr(detail, "monotonic", lambda: now[0])
    monkeypatch.setattr(detail_limits, "monotonic", lambda: now[0])
    # 20 open issues: details that can still change, so not settled.
    poll = _poll_github_with(
        monkeypatch,
        [
            Event(
                "github",
                "issue_opened",
                "o",
                f"{_GH}/issues/{n}",
                _REPO,
                "e",
                _AT,
                f"i{n}",
                {},
            )
            for n in range(1, 21)
        ],
    )
    poll()
    assert len(calls) == 20
    # The next */5 poll reuses every warm detail instead of fetching all again.
    now[0] += 300
    poll()
    assert len(calls) == 20, f"second poll made {len(calls) - 20} detail requests"
    # A first open until the poll after that is still a cache hit.
    with closing(TestClient(app)) as client:
        now[0] += 299
        assert client.get(f"{_BASE}/1/detail").status_code == 200
    assert len(calls) == 20
    # That poll refreshes them, since they would expire before the next one.
    now[0] += 1
    poll()
    assert len(calls) == 40


def test_warm_stops_at_its_deadline_when_the_upstream_hangs(
    request_detail, monkeypatch
):
    calls, now = [], [1000.0]

    # every request runs into its 10 s timeout
    def hang(path, accept=None, environ=None, *, deadline=None):
        calls.append(path)
        now[0] += 10
        raise github.GitHubError("timeout", "GitHub query timed out")

    monkeypatch.setattr(github, "_get", hang)
    monkeypatch.setattr(detail, "monotonic", lambda: now[0])
    monkeypatch.setattr(detail_limits, "monotonic", lambda: now[0])
    poll = _poll_github_with(
        monkeypatch,
        [
            Event(
                "github",
                "issue_opened",
                "o",
                f"{_GH}/issues/{n}",
                _REPO,
                "e",
                _AT,
                f"i{n}",
                {},
            )
            for n in range(1, 21)
        ],
    )
    poll()
    # 20 events x 10 s would hold the scheduler thread 200 s; the warm gives up after 60 s.
    assert len(calls) == 6


def test_poll_warms_linear_details(request_detail, monkeypatch):
    from nm_svc_activity import runner

    fetched = []

    def issue_detail(identifier, *, deadline):
        fetched.append(identifier)
        return _fixture("linear")["data"]["issue"]

    def event(n):
        url = f"https://linear.app/example/issue/ENG-{n}/title"
        return Event("linear", "comment", "c", url, "ENG", "example", _AT, f"l{n}", {})

    with closing(connect("activity")) as db, db:  # a GitHub event is not warmed here
        store.upsert_events(
            db, [Event("github", "push", "p", _GH, _REPO, None, _AT, "g1", {})]
        )
    monkeypatch.setattr(linear, "issue_detail", issue_detail)
    monkeypatch.setattr(
        linear, "poll", lambda cursor: ([event(n) for n in range(1, 31)], cursor)
    )
    runner.poll_linear()
    # Bounded: the newest 20 (here also the ones the poll just stored), Linear only.
    assert len(fetched) == 20 and "ENG-30" in fetched and "ENG-10" not in fetched


def test_warm_skips_one_failing_event_and_stops_at_a_rate_limit(
    request_detail, monkeypatch
):
    from nm_svc_activity import runner

    fetched, rate_limited, batch = [], [False], []

    def handle(request):
        fetched.append(json.loads(request.content)["variables"]["issue"])
        if rate_limited[0]:
            return _json_reply(
                400, {"errors": [{"extensions": {"code": "RATELIMITED"}}]}
            )
        if fetched[-1] == "ENG-3":  # this one issue always fails
            return _json_reply(200, {"errors": [{"message": "Entity not found"}]})
        return _json_reply(200, _fixture("linear"))

    def event(n):
        url = f"https://linear.app/example/issue/ENG-{n}/title"
        return Event("linear", "comment", "c", url, "ENG", "example", _AT, f"l{n}", {})

    monkeypatch.setenv("LINEAR_API_KEY", "lin_api_fake")
    _stub_http(monkeypatch, handle)
    monkeypatch.setattr(linear, "poll", lambda cursor: (batch, cursor))
    batch[:] = [event(n) for n in range(1, 6)]
    runner.poll_linear()
    # The failing issue in the middle does not stop the warm; the others are cached.
    assert sorted(fetched) == [f"ENG-{n}" for n in range(1, 6)]
    assert len(detail._cache) == 4

    # A rate limit fails for every later issue too: the warm stops at the first one.
    fetched.clear()
    rate_limited[0] = True
    batch[:] = [event(n) for n in range(6, 9)]
    runner.poll_linear()
    assert len(fetched) == 1


_TICKET_URL = "/tasks?view=tickets&project=NM&id=NM-1"


def _stub_tasks(monkeypatch, *replies):
    from nm_svc_activity import ticket_context

    requests = []
    responses = iter(replies)
    port = ticket_context.load_manifest(ticket_context._TASKS_MANIFEST).port

    def handle(request):
        assert (request.url.host, request.url.port) == ("127.0.0.1", port)
        requests.append((request.method, request.url.path))
        reply = next(responses)
        if isinstance(reply, Exception):
            raise reply
        return _json_reply(*reply)

    _stub_http(monkeypatch, handle)
    return requests


def _tasks_context(**changes):
    return {
        "kind": "ticket_status_changed",
        "ticket": {
            "key": "NM-1",
            "title": "Ticket",
            "status": "done",
            "priority": "none",
            "project": {"id": "project", "key": "NM", "name": "Neenmachine"},
            "arc": None,
            "body": "Description",
        },
        "before_status": "todo",
        "after_status": "in_progress",
        "comment_id": None,
        "comments": [],
        **changes,
    }


@pytest.mark.parametrize(
    ("before", "after", "change"),
    [
        (
            "todo",
            "in_progress",
            {"type": "status", "before": "todo", "after": "in_progress"},
        ),
        (
            None,
            "in_progress",
            {"type": "status", "before": None, "after": "in_progress"},
        ),
        (None, None, {"type": "other", "label": "Status changed"}),
    ],
)
def test_ticket_detail_status(request_detail, monkeypatch, before, after, change):
    snapshot = _tasks_context(before_status=before, after_status=after)
    requests = _stub_tasks(monkeypatch, (200, snapshot))
    response = request_detail(
        "neenmachine", "ticket_status_changed", _TICKET_URL, external_id="task_event:27"
    )
    assert response.status_code == 200
    payload = response.json()
    assert "external_id" not in payload["event"] and "extra" not in payload["event"]
    assert payload["detail"] == {
        "type": "neenmachine_ticket",
        "url": _TICKET_URL,
        "ticket": snapshot["ticket"],
        "change": change,
        "comments": [],
    }
    assert requests == [("GET", "/tasks/api/events/27/context")]


def test_ticket_detail_marks_comment(request_detail, monkeypatch):
    comment = {
        "id": "comment",
        "body": "This event",
        "created_at": _AT,
        "author": {"name": "example", "login": None},
        "event": True,
    }
    _stub_tasks(
        monkeypatch,
        (
            200,
            _tasks_context(
                kind="ticket_commented",
                before_status=None,
                after_status=None,
                comment_id="comment",
                comments=[comment],
            ),
        ),
    )
    response = request_detail(
        "neenmachine", "ticket_commented", _TICKET_URL, external_id="task_event:31"
    )
    assert response.status_code == 200
    parent = response.json()["detail"]
    assert parent["change"] == {"type": "comment", "comment_id": "comment"}
    assert parent["comments"] == [comment]


@pytest.mark.parametrize(
    ("reply", "status", "error"),
    [
        ((404, {}), 404, "Ticket unavailable"),
        ((500, {}), 502, "Could not load the ticket context."),
        ((200, {"ticket": {}}), 502, "Could not load the ticket context."),
        (
            httpx2.ReadTimeout("fixture timeout"),
            502,
            "Could not load the ticket context.",
        ),
        (
            httpx2.ConnectError("fixture refusal"),
            502,
            "Could not load the ticket context.",
        ),
    ],
)
def test_ticket_detail_maps_failures_without_caching(
    request_detail, monkeypatch, reply, status, error
):
    _stub_tasks(monkeypatch, reply)
    response = request_detail(
        "neenmachine", "ticket_status_changed", _TICKET_URL, external_id="task_event:27"
    )
    assert response.status_code == status
    payload = response.json()
    assert payload["event"]["url"] == _TICKET_URL
    assert payload["detail"] is None and payload["error"] == error
    assert not detail._cache


@pytest.mark.parametrize(
    "external_id", ["task_event:01", "task_event:9223372036854775808", "task_event:1/2"]
)
def test_ticket_detail_validates_sequence_before_fetch(
    request_detail, monkeypatch, external_id
):
    requests = _stub_tasks(monkeypatch)
    response = request_detail(
        "neenmachine", "ticket_status_changed", _TICKET_URL, external_id=external_id
    )
    assert response.status_code == 502
    assert requests == []


@pytest.mark.parametrize("inline", [False, True])
@pytest.mark.parametrize("drift", [False, True])
def test_github_comment_window(request_detail, monkeypatch, inline, drift):
    fixture = _fixture("github")
    parent = "pulls/9" if inline else "issues/7"
    event_path = "pull/9#discussion_r106" if inline else "issues/7#issuecomment-106"
    exact = "pulls/comments/106" if inline else "issues/comments/106"
    parent_row = fixture["pull" if inline else "issue"]
    parent_row["review_comments" if inline else "comments"] = 14
    rows = [{"id": n, "body": str(n), "created_at": _AT} for n in range(101, 115)]
    long_body = "credential\n" + "€" * 8192
    monkeypatch.setenv("GH_TOKEN", "credential")
    event = dict(rows[5], body=long_body, html_url=f"{_GH}/{event_path}")
    responses = {
        parent: (parent_row, {}),
        exact: (event, {}),
        f"{parent}/comments?per_page=1&since=2026-12-01T02%3A59%3A59Z": (
            [event],
            {b"link": b'<https://other.invalid/?page=9>; rel="last"'},
        ),
        f"{parent}/comments?per_page=5&page=2": (
            rows[6:11] if drift else rows[5:10],
            {},
        ),
    }
    responses[f"{parent}/comments?per_page=100&page=1"] = (
        rows[:7],
        {b"link": b'<https://other.invalid/>; rel="next"'},
    )
    responses[f"{parent}/comments?per_page=100&page=2"] = rows[7:], {}
    rows[5] = event
    responses[f"{parent}/comments?per_page=100&page=1"][0][5] = event
    if not drift:
        responses[f"{parent}/comments?per_page=5&page=1"] = rows[:5], {}
    if inline:
        responses.update(
            {
                "pulls/9/reviews?per_page=1": ([], {}),
                "pulls/9/reviews?per_page=20": ([], {}),
                f"commits/{'a' * 40}/check-runs?per_page=100": (
                    {"total_count": 0, "check_runs": []},
                    {},
                ),
            }
        )
    calls = []

    def get(path, accept=None, environ=None, *, deadline=None):
        calls.append(path)
        assert path.startswith(f"repos/{_REPO}/")
        return responses[path.removeprefix(f"repos/{_REPO}/")]

    monkeypatch.setattr(github, "_get", get)
    response = request_detail("github", "comment", f"{_GH}/{event_path}")
    assert response.status_code == 200
    parent_context = response.json()["detail"]
    assert parent_context["context"]["type"] == ("pr" if inline else "issue")
    assert parent_context["body"] == parent_row["body"]
    assert (parent_context["checks"] is not None) == inline
    assert parent_context["problems"] == {}
    window = parent_context["conversation"]
    assert [item["id"] for item in window["items"]] == [str(n) for n in range(101, 115)]
    (shown,) = [item for item in window["items"] if item["event"]]
    assert shown["id"] == "106" and shown["body"] == long_body.replace(
        "credential", "[redacted]"
    )


@pytest.mark.parametrize("event_id", [4, 21])
def test_github_review_and_check_summary(request_detail, monkeypatch, event_id):
    parent = _fixture("github")["pull"]
    rows = [
        {"id": n, "state": "COMMENTED", "user": {"login": str(n)}, "submitted_at": _AT}
        for n in range(1, 22)
    ]
    rows[0].update(state="APPROVED", user={"login": "author"})
    rows[1].update(state="CHANGES_REQUESTED", user={"login": "Author"})
    rows[2].update(state="PENDING", user={"login": "AUTHOR"}, submitted_at=None)
    rows[-1].update(state="APPROVED")  # cannot change the first-20 summary
    checks = [
        {"status": "completed", "conclusion": c}
        for c in ("success", "failure", "neutral")
    ]
    checks += [{"status": "in_progress", "conclusion": None}] * 97 + [
        {"status": "completed", "conclusion": "success"}
    ]
    responses = {
        "pulls/9": (parent, {}),
        "pulls/9/reviews?per_page=100&page=1": (rows, {}),
        "pulls/9/reviews?per_page=20": (rows, {}),
        "pulls/9/reviews?per_page=1": (
            [rows[0]],
            {
                b"link": b'<https://api.github.com/?page=2>; rel="next", <https://api.github.com/?page=21>; rel="last"'
            },
        ),
        f"commits/{'a' * 40}/check-runs?per_page=100": (
            {"total_count": 101, "check_runs": checks},
            {},
        ),
    }
    calls = []

    def get(path, accept=None, environ=None, *, deadline=None):
        calls.append(path)
        if "check-runs" in path:
            assert accept == "application/vnd.github+json"
        return responses[path.removeprefix(f"repos/{_REPO}/")]

    monkeypatch.setattr(github, "_get", get)
    response = request_detail(
        "github", "review", f"{_GH}/pull/9#pullrequestreview-{event_id}"
    )
    context = response.json()["detail"]
    assert response.status_code == 200 and context["problems"] == {}
    assert context["checks"] == {
        "total": 101,
        "passed": 1,
        "failed": 1,
        "pending": 97,
        "other": 1,
        "truncated": True,
    }
    assert context["reviews"] == {
        "total": 21,
        "approved": 0,
        "changes_requested": 1,
        "commented": 17,
        "dismissed": 0,
        "truncated": True,
    }
    items = context["conversation"]["items"]
    assert [item["id"] for item in items] == [str(n) for n in range(1, 22)]
    assert [item["id"] for item in items if item["event"]] == [str(event_id)]
    assert len(calls) == 5


@pytest.mark.parametrize(
    ("kind", "status", "expected"),
    [
        ("http", 403, 403),
        ("http", 500, 502),
        ("rate_limit", 403, 503),
    ],
)
def test_github_parent_errors(request_detail, monkeypatch, kind, status, expected):
    def get(path, accept=None, environ=None, *, deadline=None):
        raise github.GitHubError(kind, "private error", status=status)

    monkeypatch.setattr(github, "_get", get)
    response = request_detail("github", "pr_opened", f"{_GH}/pull/9")
    assert response.status_code == expected
    assert response.json()["event"] and response.json()["detail"] is None
    assert "private error" not in response.text


@pytest.mark.parametrize(
    "patch",
    [{"number": True}, {"state": {"open": True}}, {"body": []}, {"pull_request": {}}],
)
def test_github_parent_rejects_invalid_shape(request_detail, monkeypatch, patch):
    issue = {**_fixture("github")["issue"], **patch}
    _github_responses(monkeypatch, {"issues/7": (issue, {})})
    response = request_detail("github", "issue_opened", f"{_GH}/issues/7")
    assert response.status_code == 502 and response.json()["detail"] is None


def test_github_partial_detail_preserves_parent(request_detail, monkeypatch):
    fixture = _fixture("github")
    parent = dict(fixture["pull"], comments=2)
    responses = {
        "pulls/9": (parent, {}),
        "pulls/9/reviews?per_page=20": ([dict(fixture["review"], state={})], {}),
        "pulls/9/reviews?per_page=1": ([fixture["review"]], {}),
        "issues/9/comments?per_page=100&page=1": ([{"id": True}, {}], {}),
    }

    def get(path, accept=None, environ=None, *, deadline=None):
        if "check-runs" in path:
            raise github.GitHubError("rate_limit", "private", status=429)
        if "issues/comments/123" in path:
            raise github.GitHubError("http", "private", status=404)
        return responses[path.removeprefix(f"repos/{_REPO}/")]

    monkeypatch.setattr(github, "_get", get)
    response = request_detail("github", "comment", f"{_GH}/pull/9#issuecomment-123")
    assert response.status_code == 200
    context = response.json()["detail"]
    assert context["body"] == parent["body"]
    assert (
        context["checks"] is None
        and context["reviews"] is None
        and context["conversation"] is None
    )
    assert context["problems"] == {
        "checks": "rate_limit",
        "reviews": "upstream",
        "conversation": "upstream",
    }
    assert "private" not in response.text


def test_github_over_ceiling_never_returns_a_prefix(request_detail, monkeypatch):
    fixture = _fixture("github")["issue"]
    fixture["body"] = "Prefix should not appear. " + "🙂" * 524288
    _github_responses(monkeypatch, {"issues/7": (fixture, {})})
    response = request_detail("github", "issue_opened", f"{_GH}/issues/7")
    assert response.status_code == 413
    assert response.json()["code"] == "detail_too_large"
    assert response.json()["detail"] is None
    assert "Prefix should not appear" not in response.text


def test_linear_rejects_oversized_raw_response(request_detail, monkeypatch):
    monkeypatch.setenv("LINEAR_API_KEY", "fixture-only-key")

    _stub_http(
        monkeypatch,
        lambda request: httpx2.Response(
            200, stream=httpx2.ByteStream(b" " * (8 * 1024**2 + 1))
        ),
    )
    response = request_detail(
        "linear", "comment", f"{_LINEAR}#comment-123", scope="ENG"
    )
    assert response.status_code == 413
    assert response.json()["code"] == "detail_too_large"
    assert response.json()["detail"] is None


def test_tasks_context_delivers_full_stored_detail(request_detail, monkeypatch):
    snapshot = _tasks_context()
    snapshot["ticket"]["body"] = "🙂" * 4097
    snapshot["comments"] = [
        {
            "id": str(n),
            "author": {"name": "fixture", "login": None},
            "body": "é" * 4097 if n == 501 else str(n),
            "created_at": _AT,
            "event": False,
        }
        for n in range(1, 502)
    ]
    _stub_tasks(monkeypatch, (200, snapshot))
    response = request_detail(
        "neenmachine", "ticket_status_changed", _TICKET_URL, external_id="task_event:27"
    )
    assert response.status_code == 200
    assert response.json()["detail"]["ticket"]["body"] == snapshot["ticket"]["body"]
    assert response.json()["detail"]["comments"] == snapshot["comments"]


@pytest.fixture
def paged_detail(request_detail, monkeypatch):
    """Feed real pagination with inert local transport responses."""

    def install(source, *, more_after_2000=False, spend=lambda timeout: None):
        parent_body = "private-parent-sentinel"

        def page(n, timeout):
            spend(timeout)
            rows = [
                {"id": i, "body": f"private-comment-sentinel-{i}"}
                for i in range((n - 1) * 100 + 1, min(n * 100, 2001) + 1)
            ]
            return n < (21 if more_after_2000 else 20), rows

        if source == "github":
            # Keep the actual gh response decoder and page-link parser in the path.
            monkeypatch.setattr(github, "_get", _REAL_GITHUB_GET)

            def cli(command, env, *, timeout=10):
                path = command[-1]
                headers = b""
                if "?" not in path:
                    spend(timeout)
                    data = {
                        **_fixture("github")["issue"],
                        "body": parent_body,
                        "comments": 0 if path.endswith("/8") else 2000,
                        "number": int(path.rsplit("/", 1)[-1]),
                    }
                else:
                    more, data = page(int(path.rsplit("=", 1)[-1]), timeout)
                    if more:
                        headers = b'Link: <https://unused.invalid/>; rel="next"\r\n'
                return 0, b"HTTP/2 200\r\n" + headers + b"\r\n" + json.dumps(
                    data
                ).encode()

            monkeypatch.setattr(github, "_read_cli", cli)
            return source, "issue_opened", f"{_GH}/issues/7"

        monkeypatch.setenv("LINEAR_API_KEY", "fixture-only-key")
        issue = {**_fixture("linear")["data"]["issue"], "description": parent_body}

        def handle(request):
            variables = json.loads(request.content)["variables"]
            n = int(variables["after"] or "0") + 1
            timeout = request.extensions["timeout"]["read"]
            if variables["issue"] == "ENG-13":
                spend(timeout)
                more, rows = False, []
            else:
                more, rows = page(n, timeout)
            return _json_reply(
                200,
                {
                    "data": {
                        "issue": {
                            **issue,
                            "comments": {
                                "nodes": [
                                    {**row, "id": str(row["id"])} for row in rows
                                ],
                                "pageInfo": {
                                    "hasNextPage": more,
                                    "endCursor": str(n) if more else None,
                                },
                            },
                        }
                    }
                },
            )

        _stub_http(monkeypatch, handle)
        return source, "comment", _LINEAR

    return install


@pytest.mark.parametrize("source", ["github", "linear"])
@pytest.mark.parametrize("overflow", [False, True])
def test_conversation_item_limit(request_detail, paged_detail, source, overflow):
    response = request_detail(*paged_detail(source, more_after_2000=overflow))
    payload = response.json()
    if overflow:
        assert response.status_code == 413
        assert payload["code"] == "detail_too_large"
        assert payload["detail"] is None
        assert "private-parent-sentinel" not in response.text
        assert "private-comment-sentinel" not in response.text
    else:
        assert response.status_code == 200
        body = payload["detail"]
        items = (
            body["conversation"]["items"] if source == "github" else body["comments"]
        )
        assert len(items) == 2000
        assert items[0]["body"] == "private-comment-sentinel-1"
        assert items[-1]["body"] == "private-comment-sentinel-2000"


@pytest.mark.parametrize("source", ["github", "linear"])
def test_continuation_pages_share_detail_deadline(
    request_detail, paged_detail, monkeypatch, source
):
    now, timeouts = [1000.0], []
    monkeypatch.setattr(detail_limits, "monotonic", lambda: now[0])

    def spend(timeout):
        timeouts.append(timeout)
        now[0] += min(8, timeout)
        if timeout < 8:
            if source == "github":
                raise subprocess.TimeoutExpired("gh", timeout)
            raise httpx2.ReadTimeout("fixture timeout")

    response = request_detail(*paged_detail(source, spend=spend))
    assert response.status_code == 502
    assert response.json()["detail"] is None
    assert "private-parent-sentinel" not in response.text
    assert "private-comment-sentinel" not in response.text
    assert now[0] == 1030.0
    assert timeouts == [10, 10, 10, 6]


@pytest.mark.parametrize("source", ["github", "linear"])
def test_warm_inherits_deadline_during_continuation(
    paged_detail, monkeypatch, tmp_path, source
):
    now, starts = [1000.0], []
    monkeypatch.setattr(detail, "monotonic", lambda: now[0])
    monkeypatch.setattr(detail_limits, "monotonic", lambda: now[0])

    def spend(timeout):
        starts.append(now[0])
        now[0] += min(8, timeout)
        if timeout < 8:
            if source == "github":
                raise subprocess.TimeoutExpired("gh", timeout)
            raise httpx2.ReadTimeout("fixture timeout")

    source, kind, url = paged_detail(source, spend=spend)
    # First miss uses 30s. A single-page success uses 8s, leaving 22s for the
    # third detail, which must stop during pagination rather than get a fresh 30s.
    event = {
        "source": source,
        "kind": kind,
        "url": url,
        "scope": _REPO,
        "title": "summary",
    }
    short_url = (
        url.removesuffix("7") + "8"
        if source == "github"
        else url.replace("ENG-12", "ENG-13")
    )
    detail.warm(
        [
            {**event, "id": 1},
            {**event, "id": 2, "url": short_url},
            {**event, "id": 3},
            {**event, "id": 4},
        ],
        tmp_path,
    )
    assert now[0] == 1060.0
    assert starts == [1000, 1008, 1016, 1024, 1030, 1038, 1046, 1054]


def test_linear_cancels_stalled_continuation_body(request_detail, monkeypatch):
    monkeypatch.setattr(detail_limits, "DETAIL_SECONDS", 0.5)
    monkeypatch.setenv("LINEAR_API_KEY", "fixture-only-key")
    data = _fixture("linear")
    data["data"]["issue"]["description"] = "unpublished parent"
    data["data"]["issue"]["comments"]["pageInfo"] = {
        "hasNextPage": True,
        "endCursor": "next",
    }
    reads = []

    class SlowBody(httpx2.AsyncByteStream):
        async def __aiter__(self):
            reads.append("start")
            yield b'{"data":'
            try:
                await asyncio.sleep(2)
            except asyncio.CancelledError:
                reads.append("cancelled")
                raise
            yield b"null}"

    def handle(request):
        if json.loads(request.content)["variables"]["after"] is None:
            return _json_reply(200, data)
        return httpx2.Response(200, stream=SlowBody())

    _stub_http(monkeypatch, handle)
    response = request_detail("linear", "comment", _LINEAR, scope="ENG")
    assert response.status_code == 502
    assert response.json()["detail"] is None
    assert "unpublished parent" not in response.text
    assert reads == ["start", "cancelled"]
