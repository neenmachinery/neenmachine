import http.client
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import unquote

from nm_core.github import GitHub, GitHubError

from . import linear, ticket_context
from .model import TASK_KINDS, NotConfigured

_TEXT_BYTES = 64 * 1024
_PATCH_LINES = 300
_ITEM_LIMIT = 20
_SHA = r"[0-9a-fA-F]{40}"
_NUMBER = r"[1-9][0-9]{0,18}"
# The GitHub and Linear polls run */5 (service.toml) and warm details after each poll.
_POLL_SECONDS = 300
# Each upstream request times out after 10 s; this bounds the whole warm (scheduler thread).
_WARM_SECONDS = 60
# Warm refreshes entries that expire before the next poll has warmed them again.
_WARM_AHEAD = _POLL_SECONDS + _WARM_SECONDS
# Anything that can still change (open PRs, issues, comments, tickets) lives past the
# next poll's warm window, so each detail is refetched every other poll, not every poll.
_CACHE_SECONDS = 3 * _POLL_SECONDS
# A push's SHA-named commits no longer change; PR conversation and checks can.
_SETTLED_SECONDS = 24 * 3600
_CACHE_SIZE = 256
_cache: dict[int, tuple[float, dict | None]] = {}
_cache_lock = Lock()
_LOG = logging.getLogger("nm_core.activity.detail")
_TOKEN_NAMES = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "LINEAR_API_KEY",
)


def _record(value):
    if not isinstance(value, dict):
        raise TypeError("invalid detail record")
    return value


def _items(value):
    if not isinstance(value, list):
        raise TypeError("invalid detail list")
    return value


def _text(value, line_limit=None, *, byte_limit=_TEXT_BYTES):
    if not isinstance(value, str):
        return None, False
    for name in _TOKEN_NAMES:
        if token := os.environ.get(name, "").strip():
            value = value.replace(token, "[redacted]")
    data = value.encode("utf-8", errors="replace")
    text = data[:byte_limit].decode("utf-8", errors="ignore")
    truncated = len(data) > byte_limit
    if line_limit is not None:
        lines = text.splitlines(keepends=True)
        if len(lines) > line_limit:
            text = "".join(lines[:line_limit])
            truncated = True
    return text, truncated


def _string(record, *path):
    for key in path:
        record = record.get(key) if isinstance(record, dict) else None
    return _text(record)[0]


def _count(record, key):
    value = record.get(key)
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def _labels(nodes):
    return [
        name
        for node in _items(nodes)[:50]
        if (name := _string(node, "name")) is not None
    ]


def _body(record, key="body", *, byte_limit=_TEXT_BYTES):
    text, truncated = _text(record.get(key), byte_limit=byte_limit)
    return {key: text, f"{key}_truncated": truncated}


def _pull_files(github, scope, number, pr):
    files = _items(
        github.repo_json(scope, "pulls", number, "files", per_page=_ITEM_LIMIT + 1)
    )
    preview = []
    for file in files[:_ITEM_LIMIT]:
        file = _record(file)
        patch, truncated = _text(file.get("patch"), _PATCH_LINES)
        previous = _string(file, "previous_filename")
        preview.append(
            {
                "filename": _string(file, "filename"),
                **({"previous_filename": previous} if previous else {}),
                "status": _string(file, "status"),
                "additions": _count(file, "additions"),
                "deletions": _count(file, "deletions"),
                "patch": patch,
                "patch_truncated": truncated,
            }
        )
    return {
        "files": preview,
        "files_truncated": max(len(files), _count(pr, "changed_files") or 0)
        > len(preview),
    }


_DISCUSSION = re.compile(
    rf"(pull|issues)/({_NUMBER})(?:#(issuecomment-|discussion_r|pullrequestreview-)({_NUMBER}))?"
)
_REVIEW_STATES = ("approved", "changes_requested", "commented", "dismissed")


def _discussion_target(kind, path):
    """The (target, number, anchor, item id) an event URL names, or None."""
    match = _DISCUSSION.fullmatch(path)
    if not match:
        return None
    target, _, anchor, _ = match.groups()
    if (
        (kind.startswith("pr_") and target == "pull" and not anchor)
        or (kind == "review" and target == "pull" and anchor == "pullrequestreview-")
        or (
            kind == "comment"
            and (
                anchor == "issuecomment-"
                or (target == "pull" and anchor == "discussion_r")
            )
        )
        or (kind.startswith("issue_") and target == "issues" and not anchor)
    ):
        return match.groups()
    return None


def _item_route(target, number, anchor, item_id):
    if not anchor:
        return ("pulls" if target == "pull" else "issues", number)
    return {
        "issuecomment-": ("issues", "comments", item_id),
        "discussion_r": ("pulls", "comments", item_id),
        "pullrequestreview-": ("pulls", number, "reviews", item_id),
    }[anchor]


_CONTEXT_ITEMS = 5
_CHECK_LIMIT = 100
_GITHUB_TIME = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"


def _github_problem(exc):
    if isinstance(exc, GitHubError):
        if exc.kind == "rate_limit":
            return "rate_limit"
        if exc.status == 404:
            return "missing"
        if exc.status in (401, 403) or exc.kind in (
            "allowlist",
            "auth",
            "config",
            "cli_missing",
        ):
            return "access"
    return "upstream"


def _section(read, *args):
    try:
        return read(*args), None
    except (GitHubError, KeyError, TypeError, ValueError) as exc:
        return None, _github_problem(exc)


def _checks(github, scope, parent):
    sha = _string(parent, "head", "sha")
    if not sha or not re.fullmatch(_SHA, sha):
        raise ValueError("invalid PR head")
    data = _record(
        github.repo_json(
            scope,
            "commits",
            sha,
            "check-runs",
            accept="application/vnd.github+json",
            per_page=_CHECK_LIMIT,
        )
    )
    rows = _items(data["check_runs"])
    total = _count(data, "total_count")
    if total is None or total < len(rows):
        raise ValueError("invalid check count")
    counts = {"passed": 0, "failed": 0, "pending": 0, "other": 0}
    for row in rows[:_CHECK_LIMIT]:
        row = _record(row)
        status, conclusion = row.get("status"), row.get("conclusion")
        if status in ("queued", "in_progress", "requested", "waiting", "pending"):
            bucket = "pending"
        elif status == "completed" and conclusion == "success":
            bucket = "passed"
        elif status == "completed" and conclusion in (
            "failure",
            "timed_out",
            "cancelled",
            "action_required",
            "startup_failure",
            "stale",
        ):
            bucket = "failed"
        elif status == "completed" and conclusion in ("skipped", "neutral"):
            bucket = "other"
        else:
            raise ValueError("invalid check state")
        counts[bucket] += 1
    return dict(counts, total=total, truncated=total > min(len(rows), _CHECK_LIMIT))


def _item(row, *, review=False):
    row = _record(row)
    item_id = row.get("id")
    if type(item_id) is not int or not 0 < item_id < 10**19:
        raise ValueError("invalid GitHub conversation id")
    state = row.get("state")
    if review and (
        not isinstance(state, str) or state.lower() not in (*_REVIEW_STATES, "pending")
    ):
        raise ValueError("invalid review state")
    stamp = row.get("submitted_at" if review else "created_at")
    if stamp is not None:
        if not isinstance(stamp, str) or not re.fullmatch(_GITHUB_TIME, stamp):
            raise ValueError("invalid GitHub conversation timestamp")
        datetime.fromisoformat(stamp)
    if row.get("body") is not None and not isinstance(row["body"], str):
        raise ValueError("invalid GitHub conversation body")
    return {
        "id": str(item_id),
        "author": _string(row, "user", "login"),
        "created_at": stamp,
        "state": state.lower() if review else None,
        **_body(row, byte_limit=8 * 1024),
    }


def _reviews(github, scope, number):
    rows = _items(
        github.repo_json(scope, "pulls", number, "reviews", per_page=_ITEM_LIMIT)
    )
    items = [_item(row, review=True) for row in rows[:_ITEM_LIMIT]]
    latest = {}
    # GitHub returns reviews chronologically. Drafts are not submitted decisions.
    for item in items:
        if item["author"] and item["state"] != "pending":
            latest[item["author"].lower()] = item["state"]
    return rows, {
        state: sum(value == state for value in latest.values())
        for state in _REVIEW_STATES
    }


def _window(rows, offset, total, event=None, review=False):
    items = [_item(row, review=review) for row in rows]
    ids = [item["id"] for item in items]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate GitHub conversation id")
    if event and event["id"] not in ids:
        return _event_only(event)
    if event:
        idx = ids.index(event["id"])
        items[idx] = event
        start = max(0, min(idx - 2, len(items) - _CONTEXT_ITEMS))
    else:
        start = max(0, len(items) - _CONTEXT_ITEMS)
    shown = items[start : start + _CONTEXT_ITEMS]
    return {
        "items": [
            dict(item, event=event is not None and item["id"] == event["id"])
            for item in shown
        ],
        "truncated_before": offset + start > 0,
        "truncated_after": total is None or offset + start + len(shown) < total,
    }


def _event_only(event):
    return {
        "items": [dict(event, event=True)],
        "truncated_before": True,
        "truncated_after": True,
    }


def _comment_window(github, scope, number, inline, total, event):
    if total == 0 and event is None:
        return _window([], 0, 0)
    route = ("pulls" if inline else "issues", number, "comments")
    page = max(1, ((total or 1) - 1) // _CONTEXT_ITEMS + 1)
    if event and (total is None or total > _CONTEXT_ITEMS):
        # Since filters on update time, not position. Treat the count only as a hint.
        stamp = event["created_at"] or ""
        if total is None or not stamp:
            return _event_only(event)
        since = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ") - timedelta(seconds=1)
        probe, headers = github.repo_json_with_headers(
            scope,
            *route,
            per_page=1,
            since=since.isoformat(timespec="seconds") + "Z",
        )
        link = headers.get(b"link", b"")
        last = re.search(
            rb'[?&]page=([1-9][0-9]{0,11})(?=[&>])[^>]*>;\s*rel="last"', link
        )
        tail = (
            int(last[1])
            if last
            else len(_items(probe))
            if b'rel="next"' not in link
            else 0
        )
        if not 0 < tail <= total:
            return _event_only(event)
        page = (total - tail) // _CONTEXT_ITEMS + 1

    def read(n):
        return _items(github.repo_json(scope, *route, per_page=_CONTEXT_ITEMS, page=n))[
            :_CONTEXT_ITEMS
        ]

    rows = read(page)
    offset = (page - 1) * _CONTEXT_ITEMS
    if event:
        index = next(
            (
                i
                for i, row in enumerate(rows)
                if str(_record(row).get("id")) == event["id"]
            ),
            None,
        )
        if index is None:
            return _event_only(event)
        if index < 2 and page > 1:
            rows = read(page - 1) + rows
            offset -= _CONTEXT_ITEMS
        elif (
            index + 2 >= len(rows) and total is not None and offset + len(rows) < total
        ):
            rows += read(page + 1)
    elif len(rows) < _CONTEXT_ITEMS and page > 1:
        rows = read(page - 1) + rows
        offset -= _CONTEXT_ITEMS
    return _window(rows, offset, total, event)


def _discussion(github, scope, kind, path, url):
    found = _discussion_target(kind, path)
    if not found:
        return None
    target, number, anchor, item_id = found
    pr = target == "pull"
    with_files = pr and kind.startswith("pr_")
    parent = _record(github.repo_json(scope, *_item_route(target, number, None, None)))
    title, state = _string(parent, "title"), parent.get("state")
    if (
        not title
        or state not in ("open", "closed")
        or _count(parent, "number") != int(number)
        or (parent.get("body") is not None and not isinstance(parent["body"], str))
    ):
        raise ValueError("invalid GitHub parent")
    # Issues and pulls can share the Issues API, but an issue event must not masquerade as a PR.
    if not pr and "pull_request" in parent:
        raise ValueError("unexpected pull request")
    review_event = anchor == "pullrequestreview-"
    inline = anchor == "discussion_r"
    problems = {}
    event = None
    if anchor:

        def exact():
            row = _record(github.repo_json(scope, *_item_route(*found)))
            item = _item(row, review=review_event)
            # The comment-by-id routes are repo-wide; verify the parent before showing the body.
            if item["id"] != item_id or (
                not review_event
                and (
                    not isinstance(row.get("html_url"), str)
                    or row["html_url"].lower() != url.lower()
                )
            ):
                raise ValueError("incorrect GitHub event item")
            return item

        event, error = _section(exact)
        if error:
            problems["event"] = error
    checks = reviews = conversation = None
    files = {"files": None, "files_truncated": False}
    with ThreadPoolExecutor(5) as pool:
        reads = {}
        if pr:
            reads["checks"] = pool.submit(_section, _checks, github, scope, parent)
            reads["reviews"] = pool.submit(_section, _reviews, github, scope, number)
            reads["review_count"] = pool.submit(
                _section, github.pull_review_count, scope, int(number)
            )
        if with_files:
            reads["files"] = pool.submit(
                _section, _pull_files, github, scope, number, parent
            )
        if not review_event:
            count = _count(parent, "review_comments" if inline else "comments")
            reads["conversation"] = pool.submit(
                _section, _comment_window, github, scope, number, inline, count, event
            )
        data = {}
        for name, future in reads.items():
            data[name], error = future.result()
            if error:
                problems[name] = error
    checks = data.get("checks")
    if data.get("files") is not None:
        files = data["files"]
    if data.get("reviews") is not None:
        rows, counts = data["reviews"]
        total = data.get("review_count")
        if total is not None:
            total = max(total, len(rows))
        reviews = dict(
            counts,
            total=total,
            truncated=total is None or total > min(len(rows), _ITEM_LIMIT),
        )
    if review_event and data.get("reviews") is not None:
        # shortcut: review lists have no timestamp filter; use the first page, or the exact review alone.
        conversation, error = _section(
            _window, rows[:_ITEM_LIMIT], 0, reviews["total"], event, True
        )
        if error:
            problems["conversation"] = error
    elif review_event:
        problems["conversation"] = problems["reviews"]
    else:
        conversation = data["conversation"]
    if conversation is None and event:
        conversation = _event_only(event)
    return {
        "type": "github_pr" if with_files else "github_parent",
        "context": {
            "type": "pr" if pr else "issue",
            "number": int(number),
            "title": title,
            "url": url.partition("#")[0],
        },
        "state": "merged"
        if pr and (parent.get("merged") is True or _string(parent, "merged_at"))
        else state,
        "author": _string(parent, "user", "login"),
        **_body(parent, byte_limit=16 * 1024),
        "checks": checks,
        "reviews": reviews,
        "conversation": conversation,
        "problems": problems,
        **(
            {
                **files,
                "head": _string(parent, "head", "ref"),
                "base": _string(parent, "base", "ref"),
                **{
                    key: _string(parent, key)
                    for key in ("created_at", "merged_at", "closed_at")
                },
                "labels": _labels(parent.get("labels", [])),
            }
            if with_files
            else {}
        ),
    }


def _push(github, scope, path, url):
    if m := re.fullmatch(rf"compare/({_SHA}\.\.\.{_SHA})", path):
        data = _record(github.repo_json(scope, "compare", m[1], per_page=_ITEM_LIMIT))
        rows = _items(data["commits"])
        total = _count(data, "total_commits") or 0
        truncated = max(total, len(rows)) > min(_ITEM_LIMIT, len(rows))
    elif m := re.fullmatch(rf"commit/({_SHA})", path):
        rows = [github.repo_json(scope, "commits", m[1])]
        # shortcut: without a before SHA only the tip is known; never invent the range.
        truncated = True
    else:
        return None
    commits = []
    for row in rows[:_ITEM_LIMIT]:
        row = _record(row)
        commit = _record(row["commit"])
        commits.append(
            {
                "sha": _string(row, "sha"),
                "author": _string(row, "author", "login")
                or _string(commit, "author", "name"),
                **_body(commit, "message"),
            }
        )
    return {
        "type": "github_push",
        "commits": commits,
        "commits_truncated": truncated,
        "url": url,
    }


def _github_path(event):
    scope, url = event["scope"], event["url"]
    if not scope or not url or not url.startswith(f"https://github.com/{scope}/"):
        return None
    return url.removeprefix(f"https://github.com/{scope}/")


def _release_tag(path):
    if not (m := re.fullmatch(r"releases/tag/([^/#?]+)", path)):
        return None
    tag = unquote(m[1])
    if not tag or any(part in {".", ".."} for part in tag.split("/")):
        return None
    return tag


def body_item(event):
    """The GitHub record whose body the detail shows, as path segments, or None."""
    path = _github_path(event)
    if path is None:
        return None
    if event["kind"] == "release":
        tag = _release_tag(path)
        return ("releases", "tags", tag) if tag else None
    found = _discussion_target(event["kind"], path)
    return _item_route(*found) if found else None


def _github(event, repo_root):
    scope, url, kind = event["scope"], event["url"], event["kind"]
    path = _github_path(event)
    if path is None:
        return None
    github = GitHub(repo_root)
    if kind == "push":
        return _push(github, scope, path, url)
    if kind == "create" and (m := re.fullmatch(r"tree/([^/#?]+)", path)):
        return {"type": "github_create", "ref": _text(unquote(m[1]))[0], "url": url}
    if kind == "release":
        tag = _release_tag(path)
        if tag is None:
            return None
        release = _record(github.repo_json(scope, "releases", "tags", tag))
        return {
            "type": "github_release",
            "tag": _text(tag)[0],
            "name": _string(release, "name"),
            "url": url,
            **_body(release),
        }
    return _discussion(github, scope, kind, path, url)


def _linear(event):
    url = event["url"] or ""
    match = re.match(
        r"https://linear\.app/[^/#?]+/issue/([a-zA-Z0-9_-]+-[0-9]+)(?=[/#?]|$)", url
    )
    if not match:
        return None
    issue = linear.issue_detail(match[1])
    if issue is None:
        return None
    comments = _items(_record(issue["comments"])["nodes"])
    issue_url = _string(issue, "url")
    if not issue_url or not re.fullmatch(r"https://linear\.app/[^\s\\?#]+", issue_url):
        issue_url = url.partition("#")[0]
    return {
        "type": "linear_issue",
        "identifier": _string(issue, "identifier"),
        "title": _string(issue, "title"),
        "state": _string(issue, "state", "name"),
        "assignee": _string(issue, "assignee", "displayName"),
        "priority": _count(issue, "priority"),
        "labels": _labels(_record(issue["labels"])["nodes"]),
        "project": _string(issue, "project", "name"),
        "cycle": _string(issue, "cycle", "name"),
        "cycle_number": _count(issue.get("cycle") or {}, "number"),
        "url": issue_url,
        **_body(issue, "description"),
        "comments": [
            {
                "author": _string(comment, "user", "displayName"),
                "created_at": _string(comment, "createdAt"),
                **_body(_record(comment)),
            }
            for comment in comments[:5]
        ],
    }


def _local(event):
    kind, title = event["kind"], event["title"]
    revision = (
        title.removeprefix("deployed neenmachine at ") if kind == "deploy" else None
    )
    disk = (
        re.fullmatch(r"data volume has ([0-9]{1,3}\.[0-9])% free space", title)
        if kind == "disk_low"
        else None
    )
    # The poller stores `artifact_uploaded:{id}`; the artifacts page fetches the file by that id.
    artifact = (
        re.fullmatch(r"artifact_uploaded:([0-9a-f]{32})", event["external_id"])
        if kind == "artifact_uploaded"
        else None
    )
    return {
        "type": "neenmachine",
        "revision": _text(revision)[0],
        "run_error": _text(title)[0] if kind == "run_failed" else None,
        "service": event["scope"]
        if kind in ("run_failed", "service_down", "service_up")
        else None,
        "disk_free_pct": float(disk[1]) if disk else None,
        "artifact_id": artifact[1] if artifact else None,
    }


def _ttl(detail: dict | None) -> int:
    settled = detail is not None and detail["type"] == "github_push"
    return _SETTLED_SECONDS if settled else _CACHE_SECONDS


def _cached(event_id: int, ahead: float = 0) -> tuple[bool, dict | None]:
    """Whether an entry is still valid `ahead` seconds from now, and its detail."""
    with _cache_lock:
        expires, cached = _cache.get(event_id, (0, None))
        if event_id in _cache:  # least recently used is evicted first
            _cache[event_id] = _cache.pop(event_id)
    return expires > monotonic() + ahead, cached


def resolve(event: dict, repo_root: Path) -> tuple[int, dict]:
    """Fetch a preview for a stored event, reusing a recent successful fetch."""
    hit, cached = _cached(event["id"])
    if hit:
        return 200, {"event": _public_event(event), "detail": cached, "error": None}
    return _refresh(event, repo_root)


def _refresh(event: dict, repo_root: Path) -> tuple[int, dict]:
    """Fetch and cache a preview; a failure keeps any cached entry."""
    # Concurrent misses for one id may each fetch; the last success wins.
    status, payload = _fetch(event, repo_root)
    if status == 200:
        now = monotonic()
        with _cache_lock:
            for key in [key for key, (expires, _) in _cache.items() if expires <= now]:
                del _cache[key]
            _cache.pop(event["id"], None)
            _cache[event["id"]] = (now + _ttl(payload["detail"]), payload["detail"])
            while len(_cache) > _CACHE_SIZE:
                del _cache[next(iter(_cache))]
                _LOG.info("activity detail cache evicted an entry")
    return status, payload


def warm(events: list[dict], repo_root: Path) -> None:
    """Prefetch details that would not be cached until the next poll, so a first open is a hit.

    Stops at a failure every later fetch would share (rate limit, missing or rejected
    credentials: 503) to spare the quota; skips past a failure of one event (502).
    Stops after `_WARM_SECONDS`, so the scheduler's other jobs are not held up.
    """
    failed = 0
    deadline = monotonic() + _WARM_SECONDS
    for done, event in enumerate(events):
        if _cached(event["id"], _WARM_AHEAD)[0]:
            continue
        if monotonic() >= deadline:
            _LOG.warning(
                "activity detail warm stopped: over %d s after %d of %d events",
                _WARM_SECONDS,
                done,
                len(events),
            )
            break
        status, payload = _refresh(event, repo_root)
        problems = (payload["detail"] or {}).get("problems", {})
        if status == 503 or "rate_limit" in problems.values():
            _LOG.warning(
                "activity detail warm stopped: %s %s after %d of %d events",
                event["source"],
                "rate limit" if "rate_limit" in problems.values() else status,
                done,
                len(events),
            )
            break
        failed += status == 502
    if failed:
        _LOG.warning("activity detail warm skipped %d failed events", failed)


def _public_event(event: dict) -> dict:
    return {
        key: value
        for key, value in event.items()
        if key not in {"external_id", "extra"}
    }


def _fetch(event: dict, repo_root: Path) -> tuple[int, dict]:
    """Fetch a preview for a stored event without changing the activity feed."""
    source = event["source"]
    payload = {"event": _public_event(event), "detail": None, "error": None}
    if (
        source == "neenmachine"
        and event["kind"] in TASK_KINDS
        and event["kind"] != "project_deleted"
    ):
        try:
            payload["detail"] = ticket_context.resolve(event)
        except ticket_context.TicketMissing:
            return 404, dict(payload, error="Ticket unavailable")
        except OSError, http.client.HTTPException, ValueError:
            return 502, dict(payload, error="Could not load the ticket context.")
        return 200, payload
    provider = "GitHub" if source == "github" else "Linear"
    try:
        if source == "github":
            payload["detail"] = _github(event, repo_root)
        elif source == "linear":
            payload["detail"] = _linear(event)
        elif source == "neenmachine":
            payload["detail"] = _local(event)
    except NotConfigured:
        return 503, dict(payload, error=f"{provider} is not configured")
    except linear.Unavailable:
        return 503, dict(payload, error="Linear rate limit reached or API key rejected")
    except GitHubError as exc:
        if exc.kind == "allowlist":
            return 403, dict(payload, error="GitHub repository is not allowlisted")
        if exc.kind == "rate_limit":
            return 503, dict(payload, error="GitHub rate limit reached")
        if source == "github" and body_item(event) and event["kind"] != "release":
            if exc.status == 404:
                return 404, dict(payload, error="GitHub parent unavailable")
            if exc.status == 403:
                return 403, dict(payload, error="GitHub denied access to this object")
        if exc.status == 401:
            return 503, dict(payload, error="GitHub credentials rejected")
        if exc.kind in ("config", "auth", "cli_missing"):
            return 503, dict(payload, error="GitHub is not configured")
        return 502, dict(payload, error="GitHub detail request failed")
    except RuntimeError, ValueError, KeyError, TypeError, AttributeError:
        return 502, dict(payload, error=f"{provider} detail request failed")
    return 200, payload
