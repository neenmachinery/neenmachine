import json
import subprocess
import traceback
from collections import deque
from functools import partial
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from nm_core.github import GitHub, GitHubError, user_events

# Minimal REST response fixtures with account and repository data redacted.
_PULL = {
    "base": {"repo": {"full_name": "Example/Repo"}},
    "state": "open",
    "title": "Example pull request",
    "updated_at": "2026-11-30T10:00:00Z",
    "head": {"sha": "1" * 40},
    "draft": False,
    "requested_reviewers": [{"login": "example-reviewer"}],
    "requested_teams": [{"slug": "example-team"}],
    "mergeable": None,
    "mergeable_state": "unknown",
}
_RUN = {
    "repository": {"full_name": "Example/Repo"},
    "id": 11,
    "name": "CI",
    "head_sha": "1" * 40,
    "status": "completed",
    "conclusion": "success",
}
_NEXT = b'Link: </not-the-allowlisted-path?page=2>; rel="next"\r\n'


def response(payload, headers=b"", *, status=200, stderr=b""):
    return subprocess.CompletedProcess(
        (),
        int(status >= 400),
        stdout=f"HTTP/2.0 {status} Example\r\n".encode()
        + headers
        + b"\r\n"
        + json.dumps(payload).encode(),
        stderr=stderr,
    )


def event(number):
    return {
        "repo": {"name": "Example/Repo"},
        "id": str(number),
        "type": "PushEvent",
        "created_at": f"2026-11-30T10:00:{number:02d}Z",
        "actor": {"login": "example-actor"},
    }


@pytest.fixture
def fake_gh(monkeypatch, tmp_path):
    monkeypatch.delenv("NM_GITHUB_REPOS", raising=False)
    monkeypatch.setenv("NM_HOME", str(tmp_path))
    (tmp_path / ".env").write_text("NM_GITHUB_REPOS=Example/Repo, example/other\n")
    calls = []
    responses = deque()

    def run(command, env, *, timeout):
        assert command[:-1] == ("gh", "api", "--method", "GET", "--include", "--")
        assert env["GH_PROMPT_DISABLED"] == "1"
        calls.append(urlsplit(command[-1]))
        reply = responses.popleft()
        if isinstance(reply, Exception):
            raise reply
        return reply.returncode, reply.stdout

    monkeypatch.setattr("nm_core.github._read_cli", run)
    yield GitHub(Path.cwd()), calls, responses
    assert not responses


def test_rejects_unlisted_or_invalid_repos_before_subprocess(fake_gh, monkeypatch):
    client, calls, _ = fake_gh
    for repo, kind in [
        ("example/no", "allowlist"),
        ("example/..", "repository"),
        ("example/repo?method=POST", "repository"),
        ("--method=POST", "repository"),
    ]:
        with pytest.raises(GitHubError) as rejected:
            client.open_pull_requests(repo)
        assert rejected.value.kind == kind
    monkeypatch.setenv("NM_GITHUB_REPOS", "")
    with pytest.raises(GitHubError, match="not allowlisted"):
        GitHub(Path.cwd()).poll_events("example/repo")
    assert not calls


def test_pull_pages_follow_next_and_get_mergeability(fake_gh):
    client, calls, replies = fake_gh
    replies.extend(
        [
            response([dict(_PULL, number=2)], _NEXT),
            response([dict(_PULL, number=1)]),
            response(_PULL),
            response(dict(_PULL, mergeable=False, mergeable_state="dirty")),
        ]
    )
    pulls = client.open_pull_requests("EXAMPLE/repo")
    assert [call.path for call in calls] == [
        "repos/example/repo/pulls",
        "repos/example/repo/pulls",
        "repos/example/repo/pulls/2",
        "repos/example/repo/pulls/1",
    ]
    assert [parse_qs(call.query)["page"] for call in calls[:2]] == [["1"], ["2"]]
    assert all(parse_qs(call.query)["state"] == ["open"] for call in calls[:2])
    assert [pull.number for pull in pulls] == [2, 1]
    assert pulls[0].requested_reviewers == ("example-reviewer",)
    assert pulls[0].requested_teams == ("example-team",)
    assert pulls[0].updated_at == "2026-11-30T10:00:00Z"
    assert pulls[0].mergeable is None
    assert pulls[1].mergeable is False and pulls[1].mergeable_state == "dirty"


@pytest.mark.parametrize("query", ["pull", "workflow", "event"])
def test_rejects_renamed_repository_responses(fake_gh, query):
    client, _, replies = fake_gh
    renamed = "example/renamed"
    pull = dict(_PULL, number=1, base={"repo": {"full_name": renamed}})
    if query == "pull":
        replies.extend([response([dict(_PULL, number=1)]), response(pull)])
        read = client.open_pull_requests
    elif query == "workflow":
        replies.append(
            response({"workflow_runs": [dict(_RUN, repository={"full_name": renamed})]})
        )
        read = partial(client.workflow_runs, branch="main")
    else:
        replies.append(response([dict(event(1), repo={"name": renamed})]))
        read = client.poll_events
    with pytest.raises(GitHubError, match="unexpected GitHub response") as error:
        read("example/repo")
    assert error.value.kind == "response"


def test_workflow_filters_are_get_query_data_not_cli_arguments(fake_gh):
    client, calls, replies = fake_gh
    replies.extend(
        [response({"workflow_runs": [_RUN]}), response({"workflow_runs": []})]
    )
    assert (
        client.workflow_runs("example/repo", head_sha="1" * 40)[0].conclusion
        == "success"
    )
    branch = "topic --method POST&head_sha=other"
    assert client.workflow_runs("example/repo", branch=branch) == []
    assert all(call.path == "repos/example/repo/actions/runs" for call in calls)
    assert parse_qs(calls[0].query)["head_sha"] == ["1" * 40]
    assert parse_qs(calls[1].query) == {
        "branch": [branch],
        "page": ["1"],
        "per_page": ["100"],
    }


def test_event_cursor_stops_at_last_seen_and_deduplicates_pages(fake_gh):
    client, calls, replies = fake_gh
    replies.extend(
        [
            response([event(2), event(1)]),
            response([event(5), event(4)], _NEXT),
            response([event(4), event(3), event(2), event(1)], _NEXT),
            response([event(5)]),
            response([event(5)]),
        ]
    )
    initial = client.poll_events("example/repo")
    assert initial.cursor == "2"
    assert [event.id for event in initial.events] == ["1", "2"]
    poll = client.poll_events("example/repo", initial.cursor)
    assert poll.cursor == "5"
    assert [event.id for event in poll.events] == ["3", "4", "5"]
    assert len(calls) == 3
    idle = client.poll_events("example/repo", poll.cursor)
    assert idle.cursor == "5" and not idle.events
    with pytest.raises(GitHubError) as gap:
        client.poll_events("example/repo", "2")
    assert gap.value.kind == "cursor_expired"


def test_unbounded_next_links_fail_instead_of_returning_a_partial_result(fake_gh):
    client, calls, replies = fake_gh
    replies.extend(response([], _NEXT) for _ in range(10))
    with pytest.raises(GitHubError) as error:
        client.poll_events("example/repo")
    assert error.value.kind == "page_cap"
    assert len(calls) == 10


def test_errors_omit_headers_child_output_and_query_data(fake_gh, capsys):
    client, _, replies = fake_gh
    private = "ghp_FAKE_TEST_VALUE"
    auth = f"Authorization: Bearer {private}".encode()
    replies.extend(
        [
            response(
                {"message": private},
                auth + b"\r\nRetry-After: 17\r\nX-RateLimit-Reset: 1796119200\r\n",
                status=403,
                stderr=auth,
            ),
            response({"message": private}, status=404, stderr=auth),
            response({"workflow_runs": private}),
            subprocess.TimeoutExpired(private, timeout=10, stderr=auth),
            FileNotFoundError(private),
        ]
    )
    for kind, status, retry, reset in [
        ("rate_limit", 403, 17, 1796119200),
        ("http", 404, None, None),
        ("response", None, None, None),
        ("timeout", None, None, None),
        ("cli_missing", None, None, None),
        ("ref", None, None, None),
    ]:
        with pytest.raises(GitHubError) as error:
            client.workflow_runs(
                "example/repo", branch=private + "\ud800" if kind == "ref" else private
            )
        exc = error.value
        assert (exc.kind, exc.status, exc.retry_after, exc.reset_at) == (
            kind,
            status,
            retry,
            reset,
        )
        rendered = "".join(traceback.format_exception(exc))
        assert private not in rendered and "Authorization:" not in rendered
    captured = capsys.readouterr()
    assert not captured.out and not captured.err


def test_user_events_pages_and_stops_at_cursor(fake_gh):
    _, calls, replies = fake_gh
    recent = {**event(9), "repo": {"name": "another/repo"}, "public": False}
    replies.extend(
        [
            response({"login": "example-user"}),
            response([recent, event(8)], _NEXT),
            response([event(8), event(7), event(6)], _NEXT),
        ]
    )
    assert user_events("7") == ([recent, event(8)], "9", "example-user")
    assert [call.path for call in calls] == [
        "user",
        "users/example-user/events",
        "users/example-user/events",
    ]
    assert parse_qs(calls[-1].query)["page"] == ["2"]


def test_user_events_rejects_login_path_injection(fake_gh):
    _, calls, replies = fake_gh
    replies.append(response({"login": "other/events?foo="}))
    with pytest.raises(GitHubError, match="unexpected GitHub response"):
        user_events()
    assert [call.path for call in calls] == ["user"]


def test_dotenv_token_reaches_gh_without_process_env(fake_gh, monkeypatch, tmp_path):
    # doctor does not load .env into os.environ; the client must still use its token.
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / ".env").write_text(
        "NM_GITHUB_REPOS=example/repo\nGH_TOKEN=dotenv-test-token\n"
    )
    seen = []
    monkeypatch.setattr(
        "nm_core.github._read_cli",
        lambda command, env, *, timeout: (
            0,
            (seen.append(env) or response({"login": "x"})).stdout,
        ),
    )
    assert GitHub(Path.cwd()).credential_status() == "ok"
    assert seen[0].get("GH_TOKEN") == "dotenv-test-token"


def test_repo_output_ceiling_works_before_json_decode(monkeypatch, tmp_path):
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/sh\nprintf 'HTTP/2.0 200 OK\\r\\n\\r\\n'\nexec /bin/dd if=/dev/zero bs=1048576 count=9 2>/dev/null\n"
    )
    gh.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("NM_GITHUB_REPOS", "example/repo")
    with pytest.raises(GitHubError) as error:
        GitHub(Path.cwd()).repo_json("example/repo", "issues", "1")
    assert error.value.kind == "payload_cap"
