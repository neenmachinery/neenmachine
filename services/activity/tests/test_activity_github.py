import json
from pathlib import Path

import pytest
from nm_core import github as gh
from nm_svc_activity import github, store

_REPO = "example-org/example-repo"


@pytest.fixture
def requests(tmp_path, monkeypatch):
    """Record PR title requests against an empty data dir and no .env."""
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("NM_HOME", raising=False)
    monkeypatch.setenv("NM_GITHUB_REPOS", _REPO)
    monkeypatch.setattr(github, "_REPO_ROOT", tmp_path)
    store.initialize()
    sent, titles = [], {}

    def get(endpoint, accept=None, environ=None, *, deadline=None):
        if "/actions/runs?" in endpoint:
            return {"workflow_runs": []}, {}
        sent.append(endpoint)
        title = titles[int(endpoint.rsplit("/", 1)[1])]
        if isinstance(title, Exception):
            raise title
        return {"title": title}, {}

    monkeypatch.setattr(gh, "_get", get)
    return sent, titles


def _poll(monkeypatch, rows):
    monkeypatch.setattr(github, "user_events", lambda cursor: (rows, None))
    return [event.title for event in github.poll(None)[0]]


def _pr(number, repo=_REPO, event_id=None):
    return {
        "id": event_id or str(number),
        "type": "PullRequestEvent",
        "repo": {"name": repo},
        "actor": {"login": "example-user"},
        "created_at": "2026-12-01T03:00:00Z",
        "payload": {"action": "opened", "number": number, "pull_request": {}},
    }


def test_map_user_events(requests, monkeypatch):
    monkeypatch.setenv("NM_GITHUB_REPOS", "")
    rows = json.loads(
        (Path(__file__).parent / "fixtures" / "github-events.json").read_text()
    )
    # A malicious repository name and an unsupported type must not create links.
    rows.insert(0, {**rows[0], "id": "916", "repo": {"name": "example-org/.."}})
    monkeypatch.setattr(github, "user_events", lambda cursor: (rows, "916"))
    events, cursor = github.poll(None)
    assert json.loads(cursor) == {"events": "916", "ci": {}}
    assert [
        (
            event.kind,
            event.url.removeprefix("https://github.com/example-org/example-repo"),
        )
        for event in events
    ] == [
        ("pr_opened", "/pull/24"),
        ("pr_merged", "/pull/23"),
        ("pr_closed", "/pull/22"),
        ("pr_reopened", "/pull/21"),
        ("review", "/pull/21#pullrequestreview-987"),
        ("issue_opened", "/issues/19"),
        ("issue_closed", "/issues/18"),
        ("comment", "/issues/18#issuecomment-1001"),
        ("comment", "/pull/24#issuecomment-1002"),
        ("comment", "/pull/24#discussion_r1003"),
        ("push", f"/compare/{'2' * 40}...{'1' * 40}"),
        ("push", f"/compare/{'3' * 40}...{'2' * 40}"),
        ("create", "/tree/fix%2Freadme"),
        ("create", "/tree/v1"),
        ("release", "/releases/tag/v1"),
    ]
    assert events[0].title == "opened PR #24 in example-repo"
    assert events[0].scope == "example-org/example-repo"
    assert events[0].actor == "example-user"
    assert events[10].extra == {"commit_count": 2}
    assert events[11].extra == {"commit_count": None}
    assert requests[0] == []  # no allowlisted repo, so no title requests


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


def test_pr_title_skips_repos_outside_allowlist(requests, monkeypatch):
    sent, _ = requests
    assert _poll(monkeypatch, [_pr(5, repo="example-org/other")]) == [
        "opened PR #5 in other"
    ]
    assert sent == []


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
