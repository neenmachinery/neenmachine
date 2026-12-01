import re
from datetime import datetime
from urllib.parse import quote

from nm_core.github import user_events

from .model import Event, utc_timestamp

_REPO = re.compile(r"[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*/[a-zA-Z0-9_.-]{1,100}")
_SHA = re.compile(r"[a-fA-F0-9]{40}")


def _positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def _commit(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA.fullmatch(value)) and value != "0" * 40


def _describe(
    event_type: str, payload: dict, base: str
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
            return f"pr_{action}", f"{action} PR #{number}", f"{base}/pull/{number}", {}
    elif event_type == "IssuesEvent" and action in ("opened", "closed"):
        number = payload["issue"]["number"]
        if _positive_int(number):
            return (
                f"issue_{action}",
                f"{action} issue #{number}",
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
        if event_type == "PullRequestReviewCommentEvent":
            number = payload["pull_request"]["number"]
            label, path, anchor = "PR", "pull", "discussion_r"
        else:
            issue = payload["issue"]
            number = issue["number"]
            label, path = (
                ("PR", "pull") if "pull_request" in issue else ("issue", "issues")
            )
            anchor = "issuecomment-"
        comment_id = payload["comment"]["id"]
        if _positive_int(number) and _positive_int(comment_id):
            return (
                "comment",
                f"commented on {label} #{number}",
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


def _map_event(row: dict) -> Event | None:
    try:
        repo = row["repo"]["name"]
        if not _REPO.fullmatch(repo) or repo.endswith(("/.", "/..")):
            return None
        description = _describe(
            row["type"], row["payload"], f"https://github.com/{repo}"
        )
        if description is None:
            return None
        kind, title, url, extra = description
        actor = row["actor"]["login"]
        if not isinstance(actor, str) or not actor:
            return None
        occurred_at = utc_timestamp(datetime.fromisoformat(row["created_at"]))
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        # A malformed item must not stall the entire user's activity feed.
        return None
    return Event(
        "github",
        kind,
        f"{title} in {repo.split('/')[1]}",
        url,
        repo,
        actor,
        occurred_at,
        row["id"],
        extra,
    )


def poll(cursor: str | None) -> tuple[list[Event], str | None]:
    rows, cursor = user_events(cursor)
    return [event for row in rows if (event := _map_event(row)) is not None], cursor
