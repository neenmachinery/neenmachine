import json
import logging
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote

from nm_core import accounts
from nm_core.db import connect, transaction
from nm_core.github import (
    CompletedRun,
    GitHub,
    GitHubError,
    WorkflowRun,
)

from .model import Event, NotConfigured, utc_timestamp

_LOG = logging.getLogger("nm_core.activity.github")
# This service's name in the accounts broker's policy and audit.
_CLIENT = "activity"
_CI_BRANCH = "main"
# Conclusions that decide a workflow's color; others (cancelled, skipped) do not.
_RED = frozenset({"failure", "timed_out", "startup_failure"})
# The events payload has no PR title, so each new PR costs one GET; cap them per poll.
_TITLE_FETCHES = 20
_TITLE_CHARS = 200

# Reached repos with no hook read per poll (newest push first): one request each.
_POLL_REPOS = 30
_ORG = re.compile(r"[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*")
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


# A fetched `closed_at` names the close an Events API item reports when it is this
# close to the item's `created_at`; a later close (closed, reopened, closed again)
# has a later `closed_at`, and an item that far off keeps its own time.
_CLOSE_SECONDS = 60


def _near(value: object, at: str) -> bool:
    try:
        stamp = datetime.fromisoformat(value) if isinstance(value, str) else None
        return (
            stamp is not None
            and abs((stamp - datetime.fromisoformat(at)).total_seconds())
            <= _CLOSE_SECONDS
        )
    except ValueError, TypeError:
        return False


class _Pulls:
    """PR title, merge sha, author, and close time cached in sqlite by repo and
    number; issue close times read uncached.

    The Events API payload trims these, so each item costs one GET, at most
    _TITLE_FETCHES per poll. A merged PR cached before its merge is read again
    once, since the merge sha exists only after the merge; a closed PR whose cached
    close time is not this close's is read again.
    """

    def __init__(self, db: sqlite3.Connection):
        self._db = db
        self._github: GitHub | None = None
        self._fetches = 0
        self._failed: set[tuple[str, int]] = set()

    def _read(self, repo: str, *segments: str) -> object:
        if self._fetches >= _TITLE_FETCHES:
            return None
        try:
            if self._github is None:
                self._github = GitHub(_CLIENT)
            item = self._github.repo_json(repo, *segments)
            self._fetches += 1
            return item
        except GitHubError as exc:
            # These rejections happen before any request is sent.
            self._fetches += exc.kind not in (
                "repository",
                "not_connected",
                "credential",
            )
            return None

    def __call__(
        self, repo: str, number: int, merged: bool, closed_near: str | None = None
    ) -> dict:
        """The PR fields the Events API trims. With `closed_near` (a close item's
        time) the result has `closed_at` only when that is this close's time."""
        key = (repo.lower(), number)
        row = self._db.execute(
            "SELECT title, merge_sha, author, closed_at FROM pr_titles"
            " WHERE repo = ? AND number = ?",
            key,
        ).fetchone()
        cached = (
            {"title": row[0], "merge_commit_sha": row[1], "user": {"login": row[2]}}
            if row is not None
            else {}
        )
        closed_at = row[3] if row is not None else None
        fresh = row is not None and (row[1] is not None or not merged)
        fresh &= closed_near is None or _near(closed_at, closed_near)
        if not fresh and key not in self._failed:
            pull = self._read(repo, "pulls", str(number))
            title = pull.get("title") if isinstance(pull, dict) else None
            if not isinstance(title, str):
                self._failed.add(key)
            else:
                merge_sha = (
                    pull.get("merge_commit_sha") if pull.get("merged") is True else None
                )
                author = _login(pull.get("user"))
                closed_at = _text(pull.get("closed_at"))
                with transaction(self._db, write=True):
                    self._db.execute(
                        "INSERT OR REPLACE INTO pr_titles"
                        " (repo, number, title, merge_sha, author, closed_at)"
                        " VALUES (?, ?, ?, ?, ?, ?)",
                        (*key, title, _text(merge_sha), author, closed_at),
                    )
                cached = {
                    "title": title,
                    "merge_commit_sha": merge_sha,
                    "user": {"login": author},
                }
        if closed_near is not None and _near(closed_at, closed_near):
            cached["closed_at"] = closed_at
        return cached

    def issue_closed_at(self, repo: str, number: int, near: str) -> str | None:
        """An issue's `closed_at` when it is the close at `near`, else None."""
        issue = self._read(repo, "issues", str(number))
        closed_at = issue.get("closed_at") if isinstance(issue, dict) else None
        return closed_at if _near(closed_at, near) else None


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


def _trusted(record: dict) -> bool | None:
    """Whether the author has a role on the repo, or None when the payload omits it.

    Webhooks always carry `author_association`; strangers' rows are kept but marked.
    """
    association = record.get("author_association")
    return association in _TRUSTED if isinstance(association, str) else None


def _ref(record: object, key: str) -> dict:
    side = record.get(key) if isinstance(record, dict) else None
    return side if isinstance(side, dict) else {}


def _at(value: object, fallback: str) -> str:
    """A payload timestamp in the store's format, or the delivery time when absent."""
    if not isinstance(value, str):
        return fallback
    return utc_timestamp(datetime.fromisoformat(value))


# (kind, external id, title, url, extra) for one webhook-shaped payload.
_Row = tuple[str, str, str, str, dict]


def _pull_request(payload: dict, repo: str, occurred_at: str) -> _Row | None:
    action = payload.get("action")
    if action not in ("opened", "closed", "reopened"):
        return None
    pull = payload["pull_request"]
    number = payload.get("number", pull.get("number"))
    if not _positive_int(number):
        return None
    key, head = repo.lower(), _ref(pull, "head")
    extra = {
        "repo": repo,
        "number": number,
        "head_sha": _text(head.get("sha")),
        "base": _text(_ref(pull, "base").get("ref")),
    }
    if action == "closed" and pull.get("merged") is True:
        # A PR merges once, so the id needs no time: poll and webhook always agree.
        action, external_id = "merged", f"pr:{key}#{number}:merged"
        extra |= {
            "merge_sha": _text(pull.get("merge_commit_sha")),
            "author": _login(pull.get("user")),
        }
    else:
        extra["draft"] = pull.get("draft") if type(pull.get("draft")) is bool else None
        external_id = f"pr:{key}#{number}:{action}"
        if action == "closed":
            external_id += f":{_at(pull.get('closed_at'), occurred_at)}"
        elif action == "reopened":
            external_id += f":{_at(pull.get('updated_at'), occurred_at)}"
    title = _subject(number, pull.get("title"), f"{action} PR #{number}")
    url = f"https://github.com/{repo}/pull/{number}"
    return f"pr_{action}", external_id, title, url, extra


def _review(payload: dict, repo: str, occurred_at: str) -> _Row | None:
    if payload.get("action") != "submitted":
        return None
    review = payload["review"]
    number, review_id = payload["pull_request"]["number"], review["id"]
    if not (_positive_int(number) and _positive_int(review_id)):
        return None
    state = review.get("state")
    return (
        "review",
        f"review:{review_id}",
        f"reviewed PR #{number}",
        f"https://github.com/{repo}/pull/{number}#pullrequestreview-{review_id}",
        {
            "repo": repo,
            "number": number,
            "state": state.lower() if isinstance(state, str) else None,
            "review_id": review_id,
            "trusted_author": _trusted(review),
        },
    )


def _comment(
    payload: dict, repo: str, number: object, title: object, place: tuple
) -> _Row | None:
    on, label, path, anchor = place
    comment = payload["comment"]
    comment_id = comment["id"]
    if payload.get("action") != "created" or not (
        _positive_int(number) and _positive_int(comment_id)
    ):
        return None
    return (
        "comment",
        f"comment:{comment_id}",
        _subject(number, title, f"commented on {label} #{number}"),
        f"https://github.com/{repo}/{path}/{number}#{anchor}{comment_id}",
        {
            "repo": repo,
            "number": number,
            "comment_id": comment_id,
            "on": on,
            "trusted_author": _trusted(comment),
        },
    )


def _issue_comment(payload: dict, repo: str, occurred_at: str) -> _Row | None:
    issue = payload["issue"]
    place = (
        ("pr", "PR", "pull", "issuecomment-")
        if "pull_request" in issue
        else ("issue", "issue", "issues", "issuecomment-")
    )
    return _comment(payload, repo, issue["number"], issue.get("title"), place)


def _review_comment(payload: dict, repo: str, occurred_at: str) -> _Row | None:
    number = payload["pull_request"]["number"]
    return _comment(
        payload, repo, number, None, ("review", "PR", "pull", "discussion_r")
    )


def _issues(payload: dict, repo: str, occurred_at: str) -> _Row | None:
    action, issue = payload.get("action"), payload["issue"]
    number = issue["number"]
    if action not in ("opened", "closed") or not _positive_int(number):
        return None
    external_id = f"issue:{repo.lower()}#{number}:{action}"
    if action == "closed":
        external_id += f":{_at(issue.get('closed_at'), occurred_at)}"
    return (
        f"issue_{action}",
        external_id,
        _subject(number, issue.get("title"), f"{action} issue #{number}"),
        f"https://github.com/{repo}/issues/{number}",
        {"repo": repo, "number": number, "trusted_author": _trusted(issue)},
    )


def _push(payload: dict, repo: str, occurred_at: str) -> _Row | None:
    ref, head, before = payload.get("ref"), payload.get("after"), payload.get("before")
    if not (isinstance(ref, str) and ref and _commit(head)):
        return None
    base = f"https://github.com/{repo}"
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
        f"push:{repo.lower()}:{ref}:{head}",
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


def _create(payload: dict, repo: str, occurred_at: str) -> _Row | None:
    ref, ref_type = payload.get("ref"), payload.get("ref_type")
    if ref_type not in ("branch", "tag") or not (isinstance(ref, str) and ref):
        return None
    return (
        "create",
        f"create:{repo.lower()}:{ref_type}:{ref}",
        f"created {ref_type} {ref}",
        f"https://github.com/{repo}/tree/{quote(ref, safe='')}",
        {"repo": repo, "ref_type": ref_type, "ref": ref},
    )


def _release(payload: dict, repo: str, occurred_at: str) -> _Row | None:
    if payload.get("action") != "published":
        return None
    release = payload["release"]
    tag, release_id = release["tag_name"], release["id"]
    if not (isinstance(tag, str) and tag and _positive_int(release_id)):
        return None
    return (
        "release",
        f"release:{release_id}",
        f"published release {tag}",
        f"https://github.com/{repo}/releases/tag/{quote(tag, safe='')}",
        {"repo": repo, "tag": tag, "release_id": release_id},
    )


def _workflow_run(payload: dict, repo: str, occurred_at: str) -> _Row | None:
    if payload.get("action") != "completed":
        return None
    run = payload["workflow_run"]
    pulls = run.get("pull_requests") or []
    first = pulls[0] if pulls and isinstance(pulls[0], dict) else {}
    completed = CompletedRun(
        id=run["id"],
        attempt=run["run_attempt"],
        name=run["name"],
        head_sha=run["head_sha"],
        branch=_text(run.get("head_branch")),
        event=run["event"],
        conclusion=_text(run.get("conclusion")),
        pr=first.get("number") if _positive_int(first.get("number")) else None,
        updated_at=run["updated_at"],
    )
    if not (
        _positive_int(completed.id)
        and _positive_int(completed.attempt)
        and all(
            isinstance(value, str) and value
            for value in (completed.name, completed.head_sha, completed.event)
        )
    ):
        return None
    return _ci_row(repo, completed)


# Webhook event name (X-GitHub-Event) -> its row, or None for an action not kept.
_DESCRIBE = {
    "pull_request": _pull_request,
    "pull_request_review": _review,
    "issue_comment": _issue_comment,
    "pull_request_review_comment": _review_comment,
    "issues": _issues,
    "push": _push,
    "create": _create,
    "release": _release,
    "workflow_run": _workflow_run,
}


def map_github(event: str, payload: dict, occurred_at: str) -> list[Event]:
    """Activity rows for one webhook-shaped GitHub payload; pure, no I/O.

    `event` is the webhook event name (X-GitHub-Event). `occurred_at` is the
    delivery time, used where the payload has no time for the id. Webhook
    deliveries and the poll backstop both map here, so both give the same
    external ids and the store keeps one row. Rows are data, never instructions.
    """
    describe = _DESCRIBE.get(event)
    if describe is None:
        return []
    try:
        repo = payload["repository"]["full_name"]
        if not _REPO.fullmatch(repo) or repo.endswith(("/.", "/..")):
            return []
        actor = _login(payload["sender"])
        if actor is None:
            return []
        described = describe(payload, repo, occurred_at)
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


def _from_events_api(row: dict, pulls: _Pulls) -> tuple[str, dict, str] | None:
    """Translate one Events API item to (webhook event name, payload, occurred_at)."""
    name = _WEBHOOK_NAMES.get(row.get("type"))
    if name is None:
        return None
    repo, payload = row["repo"]["name"], dict(row["payload"])
    payload |= {"repository": {"full_name": repo}, "sender": row["actor"]}
    action = payload.get("action")
    created_at = row["created_at"]
    # Close ids carry the close time. A webhook has `closed_at`; the trimmed Events
    # API item does not, so the poll reads it from the item (PR GET, cached, or
    # issue GET) and uses it when it is this close's: both paths then give one id.
    # Without it (fetch cap, read error) the item's own time is used and a close
    # seen by both paths may be stored twice.
    if name == "pull_request":
        pull = dict(payload.get("pull_request") or {})
        if action == "merged":
            payload["action"], pull["merged"] = "closed", True
        number = payload.get("number", pull.get("number"))
        merged = pull.get("merged") is True
        closing = payload["action"] == "closed" and not merged
        # The Events API payload trims the title, author, and merge sha; read them.
        missing = "title" not in pull or "user" not in pull
        missing |= merged and "merge_commit_sha" not in pull
        missing |= closing and "closed_at" not in pull
        if missing and _positive_int(number) and _REPO.fullmatch(repo):
            near = created_at if closing and "closed_at" not in pull else None
            pull = pulls(repo, number, merged, near) | pull
        payload["pull_request"] = pull
    elif name == "issues" and action == "closed":
        issue = dict(payload.get("issue") or {})
        number = issue.get("number")
        closed_at = (
            pulls.issue_closed_at(repo, number, created_at)
            if "closed_at" not in issue
            and _positive_int(number)
            and _REPO.fullmatch(repo)
            else None
        )
        if closed_at:
            issue["closed_at"] = closed_at
        payload["issue"] = issue
    elif name == "pull_request_review" and action == "created":
        payload["action"] = "submitted"
    elif name == "push":
        payload.setdefault("after", payload.get("head"))
    return name, payload, utc_timestamp(datetime.fromisoformat(created_at))


def _map_event(row: dict, pulls: _Pulls, login: str | None) -> Event | None:
    try:
        translated = _from_events_api(row, pulls)
    except KeyError, TypeError, ValueError, AttributeError, OverflowError:
        return None
    rows = map_github(*translated) if translated else []
    if not rows:
        return None
    event = rows[0]
    # The feed is the authenticated user's own, and Events API payloads omit
    # `author_association`: the user's own items are trusted, others unknown.
    if (
        "trusted_author" in event.extra
        and login
        and event.actor.casefold() == login.casefold()
    ):
        event.extra["trusted_author"] = True
    return event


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


def _ci_row(repo: str, run: CompletedRun) -> _Row:
    """One finished run attempt; the webhook and the runs list give the same row."""
    return (
        "ci_completed",
        f"ci:{repo.lower()}:{run.id}:{run.attempt}",
        f"{run.name} {run.conclusion or 'finished'} on {run.branch or '?'}",
        f"https://github.com/{repo}/actions/runs/{run.id}/attempts/{run.attempt}",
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
        kind, external_id, title, url, extra = _ci_row(repo, run)
        title += f" in {repo.split('/')[1]}"
        events.append(
            Event("github", kind, title, url, repo, None, finished, external_id, extra)
        )
    return events


def _poll_ci(
    github: GitHub, repos: list[str], previous: dict, since: dict
) -> tuple[list[Event], dict, dict]:
    """CI rows for every repo with a push in the last two weeks; a failed read keeps
    old state, and a quiet repo keeps its state until it is active again.

    Main-branch color edges, and every completed run of every branch. A repo seen
    for the first time starts its `ci_completed` window now, so old runs stay quiet.
    """
    now = utc_timestamp(datetime.now(UTC))
    events, state, windows = [], dict(previous), dict(since)
    for repo in repos:
        old = previous.get(repo, {})
        try:
            runs = github.workflow_runs(
                repo, branch=_CI_BRANCH, event="push", newest_only=True
            )
        except GitHubError:
            _LOG.warning("skipping CI activity for one repo: could not read runs")
        else:
            repo_events, state[repo] = _diff_ci(repo, runs, old, now)
            events += repo_events
        windows[repo] = since.get(repo, now)
        try:
            events += _completed(repo, github.completed_runs(repo), windows[repo])
        except GitHubError:
            _LOG.warning("skipping CI runs for one repo: could not read runs")
    return events, state, windows


def _cursor(value: str | None) -> tuple[dict, dict, dict]:
    """(per-repo events cursors, CI state, run windows); older code stored a user
    events cursor, which no read uses any more."""
    if value is None or not value.startswith("{"):
        return {}, {}, {}
    body = json.loads(value)
    return body.get("repos", {}), body["ci"], body.get("runs", {})


def _stored_ids(db: sqlite3.Connection, rows: list[dict]) -> set[str]:
    """Events API ids of the page that older code stored as external ids.

    Events API ids are not ordered across item types, so no id compare can tell
    them apart; the store can. A stored item is skipped, so it gets no second row
    under its natural id.
    """
    ids = [row["id"] for row in rows if isinstance(row.get("id"), str)]
    if not ids:
        return set()
    found = db.execute(
        "SELECT external_id FROM events WHERE source = 'github'"
        f" AND external_id IN ({','.join('?' * len(ids))})",
        ids,
    ).fetchall()
    return {row[0] for row in found}


@dataclass(frozen=True)
class _Hooks:
    """From the accounts metadata, lower-case: the account's login, orgs with our
    org hook, repos with our repo hook, and reached repos no healthy hook covers
    (newest push first; a failing hook's repos are there too). An unreadable broker
    knows no hook, so every listed repo is read."""

    login: str | None = None
    orgs: frozenset[str] = frozenset()
    repos: frozenset[str] = frozenset()
    poll: tuple[str, ...] = ()

    def covers(self, repo: str) -> bool:
        """A healthy hook delivers this repo's events, whatever its name's case."""
        repo = repo.lower()
        if repo in self.poll:
            return False
        return repo.split("/")[0] in self.orgs or repo in self.repos


def _hooks() -> _Hooks:
    try:
        payload = accounts.connections(_CLIENT)
    except accounts.AccountsError:
        return _Hooks()
    for item in payload.get("connections") or []:
        if not isinstance(item, dict) or item.get("provider") != "github":
            continue
        if item.get("status") != "connected":
            continue
        identity = (
            item.get("identity") if isinstance(item.get("identity"), dict) else {}
        )
        hooks = item.get("webhooks") if isinstance(item.get("webhooks"), dict) else {}
        return _Hooks(
            _text(identity.get("login")),
            frozenset(_lower_names(hooks.get("orgs"))),
            frozenset(_lower_names(hooks.get("repos"))),
            tuple(_lower_names(hooks.get("poll"))),
        )
    return _Hooks()


def _lower_names(values: object) -> list[str]:
    """Valid repo or org names, lower-cased, in order, each once."""
    if not isinstance(values, list):
        return []
    names = (
        value.lower()
        for value in values
        if isinstance(value, str) and (_REPO.fullmatch(value) or _ORG.fullmatch(value))
    )
    return list(dict.fromkeys(names))


def _red(ci: dict) -> list[str]:
    """Repos with a red workflow in the CI cursor: read until they pass again, even
    when no push keeps them in the active list."""
    return [
        repo
        for repo, colors in ci.items()
        if isinstance(colors, dict) and "red" in colors.values()
    ]


def poll(cursor: str | None) -> tuple[list[Event], str | None]:
    """The backstop. CI rows of every active repo and every repo with a red
    workflow; Events API items of those and of the reached repos accounts lists
    with no healthy hook, skipping repos a healthy hook covers (they arrive by
    webhook; accounts redelivers what failed once the hook is healthy again)."""
    repo_cursors, ci, runs = _cursor(cursor)
    github = GitHub(_CLIENT)
    try:
        repos = github.active_repos()
    except GitHubError as exc:
        if exc.kind == "not_connected":
            raise NotConfigured from None
        raise
    hooks = _hooks()
    ci_repos = list(dict.fromkeys([*repos, *_red(ci)]))
    cursors: dict[str, str | None] = {}
    events: list[Event] = []
    with closing(connect("activity")) as db:
        pulls = _Pulls(db)
        # Each repo once whatever its name's case; at most _POLL_REPOS of `poll`.
        read: dict[str, str] = {}
        for repo in [*ci_repos, *hooks.poll[:_POLL_REPOS]]:
            read.setdefault(repo.lower(), repo)
        for repo in read.values():
            if hooks.covers(repo):
                continue
            try:
                rows, cursors[repo] = github.repo_events(repo, repo_cursors.get(repo))
            except GitHubError:
                cursors[repo] = repo_cursors.get(repo)
                _LOG.warning("skipping events for one repo: could not read them")
                continue
            stored = _stored_ids(db, rows)
            events += [
                e
                for row in rows
                if row.get("id") not in stored
                and (e := _map_event(row, pulls, hooks.login)) is not None
            ]
    ci_events, ci, runs = _poll_ci(github, ci_repos, ci, runs)
    return events + ci_events, json.dumps(
        {"repos": cursors, "ci": ci, "runs": runs}, separators=(",", ":")
    )
