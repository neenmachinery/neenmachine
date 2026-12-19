import json
import logging
import re
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from nm_core.db import connect, transaction
from nm_core.github import GitHub, GitHubError, WorkflowRun, user_events

from .model import Event, utc_timestamp

_LOG = logging.getLogger("nm_core.activity.github")
_REPO_ROOT = Path(__file__).resolve().parents[4]
_CI_BRANCH = "main"
# Conclusions that decide a workflow's color; others (cancelled, skipped) do not.
_RED = frozenset({"failure", "timed_out", "startup_failure"})
# The events payload has no PR title, so each new PR costs one GET; cap them per poll.
_TITLE_FETCHES = 20
_TITLE_CHARS = 200

_REPO = re.compile(r"[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*/[a-zA-Z0-9_.-]{1,100}")
_SHA = re.compile(r"[a-fA-F0-9]{40}")


def _positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def _commit(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA.fullmatch(value)) and value != "0" * 40


def _subject(number: int, title: object, fallback: str) -> str:
    """Return "#<number> <title>" with control characters removed, or the fallback."""
    if not isinstance(title, str):
        return fallback
    text = " ".join("".join(c if c.isprintable() else " " for c in title).split())
    if len(text) > _TITLE_CHARS:
        text = text[: _TITLE_CHARS - 1].rstrip() + "\u2026"
    return f"#{number} {text}" if text else fallback


class _PullTitles:
    """PR titles cached in sqlite by repo and number, fetched at most _TITLE_FETCHES times."""

    def __init__(self, db: sqlite3.Connection):
        self._db = db
        self._github: GitHub | None = None
        self._fetches = 0
        self._failed: set[tuple[str, int]] = set()

    def __call__(self, repo: str, number: int) -> str | None:
        key = (repo.lower(), number)
        row = self._db.execute(
            "SELECT title FROM pr_titles WHERE repo = ? AND number = ?", key
        ).fetchone()
        if row is not None:
            return row[0]
        if key in self._failed or self._fetches >= _TITLE_FETCHES:
            return None
        title = None
        try:
            if self._github is None:
                self._github = GitHub(_REPO_ROOT)
            pull = self._github.repo_json(repo, "pulls", str(number))
            self._fetches += 1
            title = pull.get("title") if isinstance(pull, dict) else None
        except GitHubError as exc:
            # Config and allowlist rejections happen before any request is sent.
            self._fetches += exc.kind not in ("config", "allowlist", "repository")
        if not isinstance(title, str):
            self._failed.add(key)
            return None
        with transaction(self._db, write=True):
            self._db.execute(
                "INSERT OR REPLACE INTO pr_titles (repo, number, title) VALUES (?, ?, ?)",
                (*key, title),
            )
        return title


def _describe(
    event_type: str, payload: dict, base: str, pr_title: Callable[[int], str | None]
) -> tuple[str, str, str, dict] | None:
    action = payload.get("action")
    if event_type == "PullRequestEvent" and action in (
        "opened",
        "closed",
        "merged",
        "reopened",
    ):
        if (
            action == "closed"
            and (payload.get("pull_request") or {}).get("merged") is True
        ):
            action = "merged"
        number = payload.get("number")
        if _positive_int(number):
            title = _subject(number, pr_title(number), f"{action} PR #{number}")
            return f"pr_{action}", title, f"{base}/pull/{number}", {}
    elif event_type == "IssuesEvent" and action in ("opened", "closed"):
        number = payload["issue"]["number"]
        if _positive_int(number):
            return (
                f"issue_{action}",
                _subject(
                    number, payload["issue"].get("title"), f"{action} issue #{number}"
                ),
                f"{base}/issues/{number}",
                {},
            )
    elif event_type == "PullRequestReviewEvent" and action in ("created", "submitted"):
        number, review_id = payload["pull_request"]["number"], payload["review"]["id"]
        if _positive_int(number) and _positive_int(review_id):
            return (
                "review",
                f"reviewed PR #{number}",
                f"{base}/pull/{number}#pullrequestreview-{review_id}",
                {},
            )
    elif (
        event_type in ("IssueCommentEvent", "PullRequestReviewCommentEvent")
        and action == "created"
    ):
        title = None
        if event_type == "PullRequestReviewCommentEvent":
            number = payload["pull_request"]["number"]
            label, path, anchor = "PR", "pull", "discussion_r"
        else:
            issue = payload["issue"]
            number, title = issue["number"], issue.get("title")
            label, path = (
                ("PR", "pull") if "pull_request" in issue else ("issue", "issues")
            )
            anchor = "issuecomment-"
        comment_id = payload["comment"]["id"]
        if _positive_int(number) and _positive_int(comment_id):
            return (
                "comment",
                _subject(number, title, f"commented on {label} #{number}"),
                f"{base}/{path}/{number}#{anchor}{comment_id}",
                {},
            )
    elif event_type == "PushEvent":
        head, before = payload.get("head"), payload.get("before")
        if _commit(before) and _commit(head):
            base = f"{base}/compare/{before}...{head}"
        elif _commit(head):
            base = f"{base}/commit/{head}"
        count = payload.get("size")
        if type(count) is int and count >= 0:
            unit = "commit" if count == 1 else "commits"
            return "push", f"pushed {count} {unit}", base, {"commit_count": count}
        # shortcut: the current Events API omits size; don't fan out into per-repo queries.
        return "push", "pushed commits", base, {"commit_count": None}
    elif event_type == "CreateEvent" and payload.get("ref_type") in ("branch", "tag"):
        ref = payload.get("ref")
        if isinstance(ref, str) and ref:
            return (
                "create",
                f"created {payload['ref_type']} {ref}",
                f"{base}/tree/{quote(ref, safe='')}",
                {},
            )
    elif event_type == "ReleaseEvent" and action == "published":
        tag = payload["release"]["tag_name"]
        if isinstance(tag, str) and tag:
            return (
                "release",
                f"published release {tag}",
                f"{base}/releases/tag/{quote(tag, safe='')}",
                {},
            )
    return None


def _map_event(row: dict, pr_titles: _PullTitles) -> Event | None:
    try:
        repo = row["repo"]["name"]
        if not _REPO.fullmatch(repo) or repo.endswith(("/.", "/..")):
            return None
        description = _describe(
            row["type"],
            row["payload"],
            f"https://github.com/{repo}",
            lambda number: pr_titles(repo, number),
        )
        if description is None:
            return None
        kind, title, url, extra = description
        actor = row["actor"]["login"]
        if not isinstance(actor, str) or not actor:
            return None
        occurred_at = utc_timestamp(datetime.fromisoformat(row["created_at"]))
    except KeyError, TypeError, ValueError, AttributeError, OverflowError:
        # A malformed item must not stall the entire user's activity feed.
        return None
    return Event(
        "github",
        kind,
        # A "#<number> <title>" subject names the item; fallbacks name the repo.
        title if title.startswith("#") else f"{title} in {repo.split('/')[1]}",
        url,
        repo,
        actor,
        occurred_at,
        row["id"],
        extra,
    )


def _ci_colors(runs: list[WorkflowRun]) -> dict[str, tuple[str, int]]:
    """Each workflow's (red or green, run id) from its newest decisive completed run."""
    colors: dict[str, tuple[str, int]] = {}
    for run in sorted(runs, key=lambda run: run.id, reverse=True):
        if run.name in colors or run.status != "completed":
            continue
        if run.conclusion == "success":
            colors[run.name] = ("green", run.id)
        elif run.conclusion in _RED:
            colors[run.name] = ("red", run.id)
    return colors


def _diff_ci(
    repo: str, runs: list[WorkflowRun], previous: dict[str, str], now: str
) -> tuple[list[Event], dict[str, str]]:
    """Events for workflows whose color changed; a first observation is silent."""
    events, state = [], dict(previous)
    for name, (color, run_id) in sorted(_ci_colors(runs).items()):
        old = previous.get(name)
        state[name] = color
        if old is None or old == color:
            continue
        kind = "ci_failed" if color == "red" else "ci_fixed"
        verb = "failed" if color == "red" else "passes again"
        events.append(
            Event(
                "github",
                kind,
                f"{name} {verb} on {_CI_BRANCH} in {repo.split('/')[1]}",
                f"https://github.com/{repo}/actions/runs/{run_id}",
                repo,
                None,
                now,
                f"{kind}:{repo}:{run_id}:{now}",
                {"workflow": name, "run_id": run_id},
            )
        )
    return events, state


def _poll_ci(previous: dict) -> tuple[list[Event], dict]:
    """Main-branch CI edges for every allowlisted repo; a failed read keeps old state."""
    try:
        github = GitHub(_REPO_ROOT)
    except GitHubError:
        return [], previous
    now = utc_timestamp(datetime.now(UTC))
    events, state = [], {}
    for repo in github.repos:
        old = previous.get(repo, {})
        try:
            runs = github.workflow_runs(
                repo, branch=_CI_BRANCH, event="push", newest_only=True
            )
        except GitHubError:
            _LOG.warning("skipping CI activity for one repo: could not read runs")
            state[repo] = old
            continue
        repo_events, state[repo] = _diff_ci(repo, runs, old, now)
        events += repo_events
    return events, state


def _cursor(value: str | None) -> tuple[str | None, dict]:
    """(events cursor, CI state); older code stored the bare events cursor."""
    if value is None or not value.startswith("{"):
        return value, {}
    body = json.loads(value)
    return body["events"], body["ci"]


def poll(cursor: str | None) -> tuple[list[Event], str | None]:
    events_cursor, ci = _cursor(cursor)
    rows, events_cursor = user_events(events_cursor)
    with closing(connect("activity")) as db:
        titles = _PullTitles(db)
        events = [e for row in rows if (e := _map_event(row, titles)) is not None]
    ci_events, ci = _poll_ci(ci)
    return events + ci_events, json.dumps(
        {"events": events_cursor, "ci": ci}, separators=(",", ":")
    )
