import json
from pathlib import Path

from nm_svc_activity import github


def test_map_user_events(monkeypatch):
    rows = json.loads(
        (Path(__file__).parent / "fixtures" / "github-events.json").read_text()
    )
    # A malicious repository name and an unsupported type must not create links.
    rows.insert(0, {**rows[0], "id": "916", "repo": {"name": "example-org/.."}})
    monkeypatch.setattr(github, "user_events", lambda cursor: (rows, "916"))
    events, cursor = github.poll(None)
    assert cursor == "916"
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
