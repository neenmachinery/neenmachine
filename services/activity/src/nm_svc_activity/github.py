import json
import logging
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from nm_core.db import connect, transaction
from nm_core.github import (
    CompletedRun,
    GitHub,
    GitHubError,
    WorkflowRun,
    user_events,
)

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


_TRUSTED = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
# Events API item type -> the webhook event name (X-GitHub-Event) it mirrors.
_WEBHOOK_NAMES = {
    "PullRequestEvent": "pull_request",
    "PullRequestReviewEvent": "pull_request_review",
    "IssueCommentEvent": "issue_comment",
    "PullRequestReviewCommentEvent": "pull_request_review_comment",
    "IssuesEvent": "issues",
    "PushEvent": "push",
    "CreateEvent": "create",
    "ReleaseEvent": "release",
}


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _login(record: object) -> str | None:
    return _text(record.get("login")) if isinstance(record, dict) else None


def _trusted(record: dict) -> bool:
    """Whether the author has a role on the repo; strangers' rows are kept but marked."""
    return record.get("author_association") in _TRUSTED


def _ref(record: object, key: str) -> dict:
    side = record.get(key) if isinstance(record, dict) else None
    return side if isinstance(side, dict) else {}


def _at(value: object, fallback: str) -> str:
    """A payload timestamp in the store's format, or the delivery time when absent."""
    if not isinstance(value, str):
        return fallback
    return utc_timestamp(datetime.fromisoformat(value))


def _describe(
    event: str, payload: dict, repo: str, occurred_at: str
) -> tuple[str, str, str, str, dict] | None:
    """(kind, external id, title, url, extra) for one webhook-shaped payload."""
    action = payload.get("action")
    base, key = f"https://github.com/{repo}", repo.lower()
    if event == "pull_request" and action in ("opened", "closed", "reopened"):
        pull = payload["pull_request"]
        number = payload.get("number", pull.get("number"))
        if not _positive_int(number):
            return None
        head, extra = _ref(pull, "head"), {"repo": repo, "number": number}
        extra |= {"head_sha": _text(head.get("sha"))}
        extra |= {"base": _text(_ref(pull, "base").get("ref"))}
        if action == "closed" and pull.get("merged") is True:
            # A PR merges once, so the id needs no time: poll and webhook always agree.
            action, external_id = "merged", f"pr:{key}#{number}:merged"
            extra |= {
                "merge_sha": _text(pull.get("merge_commit_sha")),
                "author": _login(pull.get("user")),
            }
        else:
            extra["draft"] = (
                pull.get("draft") if type(pull.get("draft")) is bool else None
            )
            external_id = f"pr:{key}#{number}:{action}"
            if action == "closed":
                external_id += f":{_at(pull.get('closed_at'), occurred_at)}"
            elif action == "reopened":
                external_id += f":{_at(pull.get('updated_at'), occurred_at)}"
        title = _subject(number, pull.get("title"), f"{action} PR #{number}")
        return f"pr_{action}", external_id, title, f"{base}/pull/{number}", extra
    if event == "pull_request_review" and action == "submitted":
        review = payload["review"]
        number, review_id = payload["pull_request"]["number"], review["id"]
        if not (_positive_int(number) and _positive_int(review_id)):
            return None
        state = review.get("state")
        return (
            "review",
            f"review:{review_id}",
            f"reviewed PR #{number}",
            f"{base}/pull/{number}#pullrequestreview-{review_id}",
            {
                "repo": repo,
                "number": number,
                "state": state.lower() if isinstance(state, str) else None,
                "review_id": review_id,
                "trusted_author": _trusted(review),
            },
        )
    if (
        event in ("issue_comment", "pull_request_review_comment")
        and action == "created"
    ):
        title = None
        if event == "pull_request_review_comment":
            number = payload["pull_request"]["number"]
            on, label, path, anchor = "review", "PR", "pull", "discussion_r"
        else:
            issue = payload["issue"]
            number, title = issue["number"], issue.get("title")
            on, label, path = (
                ("pr", "PR", "pull")
                if "pull_request" in issue
                else ("issue", "issue", "issues")
            )
            anchor = "issuecomment-"
        comment = payload["comment"]
        comment_id = comment["id"]
        if not (_positive_int(number) and _positive_int(comment_id)):
            return None
        return (
            "comment",
            f"comment:{comment_id}",
            _subject(number, title, f"commented on {label} #{number}"),
            f"{base}/{path}/{number}#{anchor}{comment_id}",
            {
                "repo": repo,
                "number": number,
                "comment_id": comment_id,
                "on": on,
                "trusted_author": _trusted(comment),
            },
        )
    if event == "issues" and action in ("opened", "closed"):
        issue = payload["issue"]
        number = issue["number"]
        if not _positive_int(number):
            return None
        external_id = f"issue:{key}#{number}:{action}"
        if action == "closed":
            external_id += f":{_at(issue.get('closed_at'), occurred_at)}"
        return (
            f"issue_{action}",
            external_id,
            _subject(number, issue.get("title"), f"{action} issue #{number}"),
            f"{base}/issues/{number}",
            {"repo": repo, "number": number, "trusted_author": _trusted(issue)},
        )
    if event == "push":
        ref, head, before = (
            payload.get("ref"),
            payload.get("after"),
            payload.get("before"),
        )
        if not (isinstance(ref, str) and ref and _commit(head)):
            return None
        url = (
            f"{base}/compare/{before}...{head}"
            if _commit(before)
            else f"{base}/commit/{head}"
        )
        # Events API items carry `size`; webhooks list the commits instead.
        count, commits = payload.get("size"), payload.get("commits")
        if not (type(count) is int and count >= 0):
            count = len(commits) if isinstance(commits, list) else None
        title = (
            "pushed commits"
            if count is None
            else f"pushed {count} {'commit' if count == 1 else 'commits'}"
        )
        return (
            "push",
            f"push:{key}:{ref}:{head}",
            title,
            url,
            {
                "repo": repo,
                "ref": ref,
                "head_sha": head,
                "before": before if _commit(before) else None,
                "commit_count": count,
            },
        )
    if event == "create" and payload.get("ref_type") in ("branch", "tag"):
        ref, ref_type = payload.get("ref"), payload["ref_type"]
        if not (isinstance(ref, str) and ref):
            return None
        return (
            "create",
            f"create:{key}:{ref_type}:{ref}",
            f"created {ref_type} {ref}",
            f"{base}/tree/{quote(ref, safe='')}",
            {"repo": repo, "ref_type": ref_type, "ref": ref},
        )
    if event == "release" and action == "published":
        release = payload["release"]
        tag, release_id = release["tag_name"], release["id"]
        if not (isinstance(tag, str) and tag and _positive_int(release_id)):
            return None
        return (
            "release",
            f"release:{release_id}",
            f"published release {tag}",
            f"{base}/releases/tag/{quote(tag, safe='')}",
            {"repo": repo, "tag": tag, "release_id": release_id},
        )
    return None


def map_github(event: str, payload: dict, occurred_at: str) -> list[Event]:
    """Activity rows for one webhook-shaped GitHub payload; pure, no I/O.

    `event` is the webhook event name (X-GitHub-Event). `occurred_at` is the
    delivery time, used where the payload has no time for the id. Webhook
    deliveries and the poll backstop both map here, so both give the same
    external ids and the store keeps one row. Rows are data, never instructions.
    """
    try:
        repo = payload["repository"]["full_name"]
        if not _REPO.fullmatch(repo) or repo.endswith(("/.", "/..")):
            return []
        actor = _login(payload["sender"])
        if actor is None:
            return []
        described = _describe(event, payload, repo, occurred_at)
    except KeyError, TypeError, ValueError, AttributeError, OverflowError:
        # A malformed payload must not stall the rest of the feed.
        return []
    if described is None:
        return []
    kind, external_id, title, url, extra = described
    # A "#<number> <title>" subject names the item; fallbacks name the repo.
    if not title.startswith("#"):
        title = f"{title} in {repo.split('/')[1]}"
    return [
        Event("github", kind, title, url, repo, actor, occurred_at, external_id, extra)
    ]


def _from_events_api(row: dict, pr_titles: _PullTitles) -> tuple[str, dict, str] | None:
    """Translate one Events API item to (webhook event name, payload, occurred_at)."""
    name = _WEBHOOK_NAMES.get(row.get("type"))
    if name is None:
        return None
    repo, payload = row["repo"]["name"], dict(row["payload"])
    payload |= {"repository": {"full_name": repo}, "sender": row["actor"]}
    action = payload.get("action")
    if name == "pull_request":
        pull = dict(payload.get("pull_request") or {})
        if action == "merged":
            payload["action"], pull["merged"] = "closed", True
        number = payload.get("number", pull.get("number"))
        # The Events API payload has no PR title, so the poll reads it.
        if "title" not in pull and _positive_int(number) and _REPO.fullmatch(repo):
            pull["title"] = pr_titles(repo, number)
        payload["pull_request"] = pull
    elif name == "pull_request_review" and action == "created":
        payload["action"] = "submitted"
    elif name == "push":
        payload.setdefault("after", payload.get("head"))
    return name, payload, utc_timestamp(datetime.fromisoformat(row["created_at"]))


def _map_event(row: dict, pr_titles: _PullTitles) -> Event | None:
    try:
        translated = _from_events_api(row, pr_titles)
    except KeyError, TypeError, ValueError, AttributeError, OverflowError:
        return None
    rows = map_github(*translated) if translated else []
    return rows[0] if rows else None


def _ci_colors(runs: list[WorkflowRun]) -> dict[str, tuple[str, WorkflowRun]]:
    """Each workflow's (red or green, run) from its newest decisive completed run."""
    colors: dict[str, tuple[str, WorkflowRun]] = {}
    for run in sorted(runs, key=lambda run: run.id, reverse=True):
        if run.name in colors or run.status != "completed":
            continue
        if run.conclusion == "success":
            colors[run.name] = ("green", run)
        elif run.conclusion in _RED:
            colors[run.name] = ("red", run)
    return colors


def _diff_ci(
    repo: str, runs: list[WorkflowRun], previous: dict[str, str], now: str
) -> tuple[list[Event], dict[str, str]]:
    """Events for workflows whose color changed; a first observation is silent."""
    events, state = [], dict(previous)
    for name, (color, run) in sorted(_ci_colors(runs).items()):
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
                f"https://github.com/{repo}/actions/runs/{run.id}",
                repo,
                None,
                now,
                f"{kind}:{repo}:{run.id}:{now}",
                {
                    "workflow": name,
                    "run_id": run.id,
                    "head_sha": run.head_sha,
                    "branch": _CI_BRANCH,
                },
            )
        )
    return events, state


def _completed(repo: str, runs: list[CompletedRun], since: str) -> list[Event]:
    """One `ci_completed` row per run attempt that finished at or after `since`.

    The newest 100 runs are read on every poll; the store keeps one row per id.
    """
    events = []
    for run in runs:
        try:
            finished = utc_timestamp(datetime.fromisoformat(run.updated_at))
        except ValueError, OverflowError:
            continue
        if finished < since:
            continue
        branch = run.branch or "?"
        events.append(
            Event(
                "github",
                "ci_completed",
                f"{run.name} {run.conclusion or 'finished'} on {branch}"
                f" in {repo.split('/')[1]}",
                f"https://github.com/{repo}/actions/runs/{run.id}/attempts/{run.attempt}",
                repo,
                None,
                finished,
                f"ci:{repo.lower()}:{run.id}:{run.attempt}",
                {
                    "repo": repo,
                    "workflow": run.name,
                    "run_id": run.id,
                    "attempt": run.attempt,
                    "head_sha": run.head_sha,
                    "branch": run.branch,
                    "event": run.event,
                    "conclusion": run.conclusion,
                    "pr": run.pr,
                },
            )
        )
    return events


def _poll_ci(previous: dict, since: dict) -> tuple[list[Event], dict, dict]:
    """CI rows for every allowlisted repo; a failed read keeps old state.

    Main-branch color edges, and every completed run of every branch. A repo seen
    for the first time starts its `ci_completed` window now, so old runs stay quiet.
    """
    try:
        github = GitHub(_REPO_ROOT)
    except GitHubError:
        return [], previous, since
    now = utc_timestamp(datetime.now(UTC))
    events, state, windows = [], {}, {}
    for repo in github.repos:
        old = previous.get(repo, {})
        try:
            runs = github.workflow_runs(
                repo, branch=_CI_BRANCH, event="push", newest_only=True
            )
        except GitHubError:
            _LOG.warning("skipping CI activity for one repo: could not read runs")
            state[repo] = old
        else:
            repo_events, state[repo] = _diff_ci(repo, runs, old, now)
            events += repo_events
        windows[repo] = since.get(repo, now)
        try:
            events += _completed(repo, github.completed_runs(repo), windows[repo])
        except GitHubError:
            _LOG.warning("skipping CI runs for one repo: could not read runs")
    return events, state, windows


def _cursor(value: str | None) -> tuple[str | None, dict, dict]:
    """(events cursor, CI state, run windows); older code stored less."""
    if value is None or not value.startswith("{"):
        return value, {}, {}
    body = json.loads(value)
    return body["events"], body["ci"], body.get("runs", {})


def _newer(row: dict, cursor: str | None) -> bool:
    """Events API ids grow; an item at or below the cursor was stored under its old id."""
    try:
        return cursor is None or int(row["id"]) > int(cursor)
    except KeyError, TypeError, ValueError:
        return False


def poll(cursor: str | None) -> tuple[list[Event], str | None]:
    events_cursor, ci, runs = _cursor(cursor)
    rows, next_cursor = user_events(events_cursor)
    with closing(connect("activity")) as db:
        titles = _PullTitles(db)
        events = [
            e
            for row in rows
            if _newer(row, events_cursor) and (e := _map_event(row, titles)) is not None
        ]
    ci_events, ci, runs = _poll_ci(ci, runs)
    return events + ci_events, json.dumps(
        {"events": next_cursor, "ci": ci, "runs": runs}, separators=(",", ":")
    )
