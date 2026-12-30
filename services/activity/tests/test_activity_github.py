import json
from contextlib import closing
from pathlib import Path

import pytest
from nm_core import github as gh
from nm_core.db import connect
from nm_core.errors import SafeError
from nm_svc_activity import github, store

_REPO = "example-org/example-repo"


@pytest.fixture
def requests(tmp_path, monkeypatch):
    """Record PR title requests against an empty data dir and no .env."""
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("NM_HOME")
    monkeypatch.setattr(gh.GitHub, "active_repos", lambda self, **_: [_REPO])
    store.initialize()
    sent, titles = [], {}

    def get(endpoint, accept=None, *, client, deadline=None):
        if "/actions/runs?" in endpoint:
            return {"workflow_runs": []}, {}
        sent.append(endpoint)
        title = titles[int(endpoint.rsplit("/", 1)[1])]
        if isinstance(title, Exception):
            raise title
        return (title if isinstance(title, dict) else {"title": title}), {}

    monkeypatch.setattr(gh, "_get", get)
    return sent, titles


def _own(monkeypatch):
    """The accounts metadata names the connected login; no hook covers the repo."""
    monkeypatch.setattr(github, "_hooks", lambda: github._Hooks(login="example-user"))


def _poll(monkeypatch, rows):
    _own(monkeypatch)
    monkeypatch.setattr(
        gh.GitHub, "repo_events", lambda self, repo, cursor: (rows, "1")
    )
    cursor = json.dumps({"repos": {_REPO: "0"}, "ci": {}})
    return [event.title for event in github.poll(cursor)[0]]


def _pr(number, repo=_REPO, event_id=None):
    return {
        "id": event_id or str(number),
        "type": "PullRequestEvent",
        "repo": {"name": repo},
        "actor": {"login": "example-user"},
        "created_at": "2026-12-01T03:00:00Z",
        "payload": {"action": "opened", "number": number, "pull_request": {}},
    }


def test_map_repo_events(requests, monkeypatch):
    _own(monkeypatch)

    def not_connected(*_args, **_kwargs):
        raise gh.GitHubError("not_connected", "GitHub is not connected")

    monkeypatch.setattr(gh, "_get", not_connected)
    rows = json.loads(
        (Path(__file__).parent / "fixtures" / "github-events.json").read_text()
    )
    # A malicious repository name and an unsupported type must not create links.
    rows.insert(0, {**rows[0], "id": "916", "repo": {"name": "example-org/.."}})
    monkeypatch.setattr(
        gh.GitHub, "repo_events", lambda self, repo, cursor: (rows, "916")
    )
    events, cursor = github.poll(json.dumps({"repos": {_REPO: "1"}, "ci": {}}))
    assert json.loads(cursor)["repos"] == {_REPO: "916"}
    repo = "example-org/example-repo"
    assert [
        (
            event.kind,
            event.url.removeprefix(f"https://github.com/{repo}"),
            event.external_id,
        )
        for event in events
    ] == [
        ("pr_opened", "/pull/24", f"pr:{repo}#24:opened"),
        ("pr_merged", "/pull/23", f"pr:{repo}#23:merged"),
        ("pr_closed", "/pull/22", f"pr:{repo}#22:closed:2026-11-30T09:00:00.000000Z"),
        (
            "pr_reopened",
            "/pull/21",
            f"pr:{repo}#21:reopened:2026-11-30T08:00:00.000000Z",
        ),
        ("review", "/pull/21#pullrequestreview-987", "review:987"),
        ("issue_opened", "/issues/19", f"issue:{repo}#19:opened"),
        (
            "issue_closed",
            "/issues/18",
            f"issue:{repo}#18:closed:2026-11-30T05:00:00.000000Z",
        ),
        ("comment", "/issues/18#issuecomment-1001", "comment:1001"),
        ("comment", "/pull/24#issuecomment-1002", "comment:1002"),
        ("comment", "/pull/24#discussion_r1003", "comment:1003"),
        (
            "push",
            f"/compare/{'2' * 40}...{'1' * 40}",
            f"push:{repo}:refs/heads/main:{'1' * 40}",
        ),
        (
            "push",
            f"/compare/{'3' * 40}...{'2' * 40}",
            f"push:{repo}:refs/heads/main:{'2' * 40}",
        ),
        ("create", "/tree/fix%2Freadme", f"create:{repo}:branch:fix/readme"),
        ("create", "/tree/v1", f"create:{repo}:tag:v1"),
        ("release", "/releases/tag/v1", "release:4242"),
    ]
    assert events[0].title == "opened PR #24 in example-repo"
    assert events[0].scope == repo
    assert events[0].actor == "example-user"
    assert events[0].extra == {
        "repo": repo,
        "number": 24,
        "head_sha": "a" * 40,
        "base": "main",
        "draft": None,
    }
    assert events[4].extra["state"] == "approved"
    # Events API payloads omit author_association: the user's own items are
    # trusted, another actor's are unknown.
    assert [e.extra["trusted_author"] for e in events[7:10]] == [True, None, True]
    assert [e.extra["on"] for e in events[7:10]] == ["issue", "pr", "review"]
    assert events[10].extra["commit_count"] == 2
    assert events[11].extra["commit_count"] is None
    assert requests[0] == []  # no allowlisted repo, so no title requests


def _webhook(**payload):
    return {
        "repository": {"full_name": _REPO},
        "sender": {"login": "example-user"},
        **payload,
    }


_PULL = {
    "number": 7,
    "title": "Add folders",
    "draft": False,
    "user": {"login": "pr-author"},
    "head": {"ref": "topic", "sha": "a" * 40},
    "base": {"ref": "main", "sha": "b" * 40},
    "merged": False,
    "merge_commit_sha": "c" * 40,
    "created_at": "2026-12-01T01:00:00Z",
    "updated_at": "2026-12-01T03:00:00Z",
    "closed_at": None,
}
_AT = "2026-12-01T03:00:05.000000Z"


@pytest.mark.parametrize(
    ("event", "payload", "kind", "external_id", "extra"),
    [
        (
            "pull_request",
            _webhook(action="opened", number=7, pull_request=_PULL),
            "pr_opened",
            f"pr:{_REPO}#7:opened",
            {"head_sha": "a" * 40, "base": "main", "draft": False},
        ),
        (
            "pull_request",
            _webhook(
                action="closed",
                number=7,
                pull_request=_PULL | {"closed_at": "2026-12-01T03:00:00Z"},
            ),
            "pr_closed",
            f"pr:{_REPO}#7:closed:2026-12-01T03:00:00.000000Z",
            {"head_sha": "a" * 40, "base": "main", "draft": False},
        ),
        (
            "pull_request",
            _webhook(
                action="closed",
                number=7,
                pull_request=_PULL
                | {"merged": True, "closed_at": "2026-12-01T03:00:00Z"},
            ),
            "pr_merged",
            f"pr:{_REPO}#7:merged",
            {
                "head_sha": "a" * 40,
                "base": "main",
                "merge_sha": "c" * 40,
                "author": "pr-author",
            },
        ),
        (
            "pull_request",
            _webhook(action="reopened", number=7, pull_request=_PULL),
            "pr_reopened",
            f"pr:{_REPO}#7:reopened:2026-12-01T03:00:00.000000Z",
            {"head_sha": "a" * 40, "base": "main", "draft": False},
        ),
        (
            "pull_request_review",
            _webhook(
                action="submitted",
                pull_request=_PULL,
                review={
                    "id": 55,
                    "state": "changes_requested",
                    "author_association": "COLLABORATOR",
                },
            ),
            "review",
            "review:55",
            {"state": "changes_requested", "review_id": 55, "trusted_author": True},
        ),
        (
            "issue_comment",
            _webhook(
                action="created",
                issue={"number": 7, "title": "Add folders", "pull_request": {}},
                comment={"id": 66, "author_association": "NONE"},
            ),
            "comment",
            "comment:66",
            {"comment_id": 66, "on": "pr", "trusted_author": False},
        ),
        (
            "pull_request_review_comment",
            _webhook(
                action="created",
                pull_request=_PULL,
                comment={"id": 67, "author_association": "MEMBER"},
            ),
            "comment",
            "comment:67",
            {"comment_id": 67, "on": "review", "trusted_author": True},
        ),
    ],
)
def test_map_github_webhook_payloads(event, payload, kind, external_id, extra):
    (row,) = github.map_github(event, payload, _AT)
    assert (row.kind, row.external_id, row.scope, row.actor, row.occurred_at) == (
        kind,
        external_id,
        _REPO,
        "example-user",
        _AT,
    )
    assert row.extra == {"repo": _REPO, "number": 7, **extra}


def test_events_api_item_maps_to_the_webhook_id_of_the_same_merge(requests):
    webhook = github.map_github(
        "pull_request",
        _webhook(
            action="closed",
            number=7,
            pull_request=_PULL | {"merged": True, "closed_at": "2026-12-01T03:00:00Z"},
        ),
        _AT,
    )
    # The Events API reports the same merge with its own action and a trimmed PR.
    item = {
        **_pr(7, event_id="5001"),
        "created_at": "2026-12-01T03:00:01Z",
        "payload": {
            "action": "merged",
            "number": 7,
            "pull_request": {
                "number": 7,
                "head": {"ref": "topic", "sha": "a" * 40},
                "base": {"ref": "main", "sha": "b" * 40},
            },
        },
    }
    sent, pulls = requests
    with closing(connect("activity")) as db:
        # Cached while open, so it has no merge sha yet: the merge reads it again.
        pulls[7] = _PULL
        github._Pulls(db)(_REPO, 7, False)
        pulls[7] = _PULL | {"merged": True}
        polled = github._map_event(item, github._Pulls(db), "example-user")
        again = github._map_event(item, github._Pulls(db), "example-user")
    assert polled.external_id == webhook[0].external_id == f"pr:{_REPO}#7:merged"
    assert (polled.kind, polled.title) == ("pr_merged", "#7 Add folders")
    assert polled.extra == again.extra == webhook[0].extra
    assert len(sent) == 2  # the third read uses the cache


def test_events_api_close_gets_the_webhook_id_from_the_pr_close_time(requests):
    """Events API items carry no closed_at and their created_at can be a second off
    the PR's: the poll reads closed_at so a close seen both ways is one row."""
    closed_at = "2026-12-01T03:00:00Z"
    webhook = github.map_github(
        "pull_request",
        _webhook(
            action="closed", number=7, pull_request=_PULL | {"closed_at": closed_at}
        ),
        _AT,
    )
    item = {
        **_pr(7, event_id="5002"),
        "created_at": "2026-12-01T03:00:01Z",
        "payload": {"action": "closed", "number": 7, "pull_request": {"number": 7}},
    }
    _, pulls = requests
    with closing(connect("activity")) as db:
        pulls[7] = _PULL  # cached while open: no close time yet
        github._Pulls(db)(_REPO, 7, False)
        pulls[7] = _PULL | {"closed_at": closed_at}
        polled = github._map_event(item, github._Pulls(db), "example-user")
    assert polled.external_id == webhook[0].external_id
    assert polled.external_id == f"pr:{_REPO}#7:closed:2026-12-01T03:00:00.000000Z"


def test_poll_keeps_items_with_smaller_ids_and_skips_old_events_api_ids(
    requests, monkeypatch
):
    """Events API ids are not ordered across types: push ids run far above PR ids."""
    requests[1].update({5: "merged", 6: "old"})
    merged = _pr(5, event_id="25400000005")
    merged["payload"] |= {"action": "merged"}
    # Stored before natural ids, under its Events API id.
    stored = _pr(6, event_id="25400000004")
    with closing(connect("activity")) as db:
        store.upsert_events(
            db,
            [
                github.Event(
                    "github",
                    "pr_opened",
                    "#6 old",
                    None,
                    _REPO,
                    "example-user",
                    "2026-12-01T03:00:00.000000Z",
                    "25400000004",
                    {},
                )
            ],
        )
        db.commit()
    # The cursor is a push item, whose id is larger than every PR item's id.
    monkeypatch.setattr(
        gh.GitHub,
        "repo_events",
        lambda self, repo, cursor: ([merged, stored], "31700000009"),
    )
    events, _ = github.poll(json.dumps({"repos": {_REPO: "31700000008"}, "ci": {}}))
    assert [event.external_id for event in events] == [f"pr:{_REPO}#5:merged"]


def _completed_run(run_id, attempt, updated_at, **fields):
    return {
        "id": run_id,
        "run_attempt": attempt,
        "name": "ci",
        "head_sha": "d" * 40,
        "head_branch": "topic",
        "event": "pull_request",
        "status": "completed",
        "conclusion": "success",
        "pull_requests": [{"number": 7}],
        "updated_at": updated_at,
        "repository": {"full_name": _REPO},
        **fields,
    }


def test_ci_completed_rows_per_run_attempt_on_every_branch(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("NM_HOME")
    monkeypatch.setattr(gh.GitHub, "active_repos", lambda self, **_: [_REPO])
    monkeypatch.setattr(
        gh.GitHub, "repo_events", lambda self, repo, cursor: ([], cursor)
    )
    store.initialize()
    completed: list[dict] = []

    def get(endpoint, accept=None, *, client, deadline=None):
        if endpoint.startswith(f"repos/{_REPO}/actions/runs?status=completed"):
            return {"workflow_runs": list(reversed(completed))}, {}
        return {"workflow_runs": []}, {}

    monkeypatch.setattr(gh, "_get", get)
    # Runs finished before the first poll stay quiet; that poll opens the window.
    completed.append(_completed_run(1, 1, "2000-01-01T00:00:00Z"))
    events, cursor = github.poll(None)
    assert events == []
    completed.extend(
        [
            _completed_run(2, 1, "2999-01-01T00:00:00Z", conclusion="failure"),
            _completed_run(2, 2, "2999-01-01T00:10:00Z"),
            _completed_run(
                3,
                1,
                "2999-01-01T00:20:00Z",
                head_branch="main",
                event="push",
                pull_requests=[],
            ),
        ]
    )
    events, cursor = github.poll(cursor)
    assert [(e.kind, e.external_id) for e in events] == [
        ("ci_completed", f"ci:{_REPO}:3:1"),
        ("ci_completed", f"ci:{_REPO}:2:2"),
        ("ci_completed", f"ci:{_REPO}:2:1"),
    ]
    assert events[2].extra == {
        "repo": _REPO,
        "workflow": "ci",
        "run_id": 2,
        "attempt": 1,
        "head_sha": "d" * 40,
        "branch": "topic",
        "event": "pull_request",
        "conclusion": "failure",
        "pr": 7,
    }
    assert events[0].extra["pr"] is None
    assert events[2].occurred_at == "2999-01-01T00:00:00.000000Z"
    # The next poll reads the same runs again; the store keeps one row per attempt.
    again, _ = github.poll(cursor)
    with closing(connect("activity")) as db:
        with db:
            store.upsert_events(db, events)
            store.upsert_events(db, again)
        (count,) = db.execute("SELECT COUNT(*) FROM events").fetchone()
    assert len(again) == 3 and count == 3


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Add folders", "#5 Add folders"),
        ("a\x00b\x1b[31m\nc\u202e  d", "#5 a b [31m c d"),
        ("x" * 500, "#5 " + "x" * 199 + "\u2026"),
        ("", "opened PR #5 in example-repo"),
        (" \t\n", "opened PR #5 in example-repo"),
        (None, "opened PR #5 in example-repo"),
        (gh.GitHubError("http", "GitHub query failed"), "opened PR #5 in example-repo"),
    ],
)
def test_pr_title(requests, monkeypatch, title, expected):
    sent, titles = requests
    titles[5] = title
    assert _poll(monkeypatch, [_pr(5)]) == [expected]
    assert len(sent) == 1


def test_pr_title_is_cached(requests, monkeypatch):
    sent, titles = requests
    titles[5] = "Add folders"
    assert _poll(monkeypatch, [_pr(5, event_id="1")]) == ["#5 Add folders"]
    assert _poll(monkeypatch, [_pr(5, event_id="2")]) == ["#5 Add folders"]
    assert len(sent) == 1


def test_pr_title_fetches_are_bounded_per_poll(requests, monkeypatch):
    sent, titles = requests
    titles.update({n: f"PR {n}" for n in range(1, 26)})
    result = _poll(monkeypatch, [_pr(n) for n in range(1, 26)])
    assert result[:20] == [f"#{n} PR {n}" for n in range(1, 21)]
    assert result[20:] == [f"opened PR #{n} in example-repo" for n in range(21, 26)]
    assert len(sent) == 20


def test_issue_comment_uses_payload_title(requests, monkeypatch):
    sent, _ = requests
    row = {
        **_pr(1),
        "type": "IssueCommentEvent",
        "payload": {
            "action": "created",
            "issue": {"number": 18, "title": "Broken preview"},
            "comment": {"id": 1001},
        },
    }
    assert _poll(monkeypatch, [row]) == ["#18 Broken preview"]
    assert sent == []


@pytest.mark.parametrize(
    ("broker", "status"), [(False, "failed"), (True, "not_configured")]
)
def test_github_poll_without_a_broker_token_runs_no_gh(
    tmp_path, monkeypatch, linear_broker, broker, status
):
    """No broker: the poll fails closed. A broker with no GitHub connection: the
    source is not configured. Neither runs gh or reads a token from elsewhere."""
    from nm_svc_activity import runner

    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GH_TOKEN", "parent-token-never-used")
    store.initialize()
    if broker:
        linear_broker({})
    monkeypatch.setattr(
        gh, "_read_cli", lambda *_a, **_k: pytest.fail("gh ran without a token")
    )
    if status == "failed":
        with pytest.raises(SafeError, match="GitHub"):
            runner.poll_github()
    else:
        runner.poll_github()
    [source] = [s for s in store.list_sources()["sources"] if s["name"] == "github"]
    assert source["status"] == status


def test_a_repo_under_a_failing_hook_is_polled_and_names_ignore_case(
    requests, monkeypatch
):
    """Accounts lists a repo in `poll` while the hook that covers it fails: the
    backstop reads it. A hook covers a repo whatever the case of its name."""
    org = _REPO.split("/")[0]
    active: list[str] = []
    read: list[str] = []
    monkeypatch.setattr(gh.GitHub, "active_repos", lambda self, **_: active)
    monkeypatch.setattr(
        gh.GitHub,
        "repo_events",
        lambda self, repo, cursor: (read.append(repo), ([], cursor))[1],
    )
    monkeypatch.setattr(gh.GitHub, "workflow_runs", lambda self, *a, **k: [])
    monkeypatch.setattr(gh.GitHub, "completed_runs", lambda self, *a, **k: [])
    cursor = json.dumps({"repos": {}, "ci": {}})

    failing = github._Hooks(orgs=frozenset({org}), poll=(_REPO,))
    monkeypatch.setattr(github, "_hooks", lambda: failing)
    github.poll(cursor)
    assert read == [_REPO]

    read.clear()
    active.append(_REPO.upper())
    monkeypatch.setattr(github, "_hooks", lambda: github._Hooks(orgs=frozenset({org})))
    github.poll(cursor)
    assert read == []
