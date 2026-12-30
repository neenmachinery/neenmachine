import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.client import HTTPException, HTTPSConnection

from nm_core import accounts
from nm_core.detail_limits import (
    CONVERSATION_ITEMS,
    UPSTREAM_BYTES,
    DetailBudget,
    DetailDeadline,
    DetailTooLarge,
)

from . import detail_http
from .model import Event, NotConfigured, utc_timestamp

_LOG = logging.getLogger("nm_core.activity.linear")
_CLIENT = "activity"
_PAGE_LIMIT = 5
# Requests per phase of one poll: issues (with their extra history pages), then comments.
_REQUEST_LIMIT = 50
_OVERLAP = timedelta(minutes=5)
_ISSUE_LABEL = "identifier title team { key }"
_HISTORY = """
    nodes {
        id createdAt actor { id displayName }
        fromAssigneeId fromAssignee { displayName } toAssigneeId toAssignee { displayName }
        toStateId toState { name type }
    }
    pageInfo { hasNextPage endCursor }
"""
_ISSUE_FIELDS = f"""
    id createdAt url {_ISSUE_LABEL}
    creator {{ id displayName }} assignee {{ id displayName }}
    history(first: 20) {{ {_HISTORY} }}
"""
_ISSUES = f"""
query ActivityIssues($window: DateComparator!, $until: DateTimeOrDuration!,
                     $after: String) {{
    issues(first: 250, after: $after, orderBy: createdAt, includeArchived: true,
           filter: {{updatedAt: $window, createdAt: {{lt: $until}}}}) {{
        nodes {{ {_ISSUE_FIELDS} }}
        pageInfo {{ hasNextPage endCursor }}
    }}
}}
"""
_COMMENTS = f"""
query ActivityComments($window: DateComparator!, $until: DateTimeOrDuration!,
                       $after: String) {{
    comments(first: 250, after: $after, orderBy: createdAt, includeArchived: true,
             filter: {{updatedAt: $window, createdAt: {{lt: $until}},
                       issue: {{null: false}}}}) {{
        nodes {{ id createdAt url user {{ id displayName }} issue {{ {_ISSUE_LABEL} }} }}
        pageInfo {{ hasNextPage endCursor }}
    }}
}}
"""
_MORE_HISTORY = f"""
query ActivityHistory($issue: String!, $after: String!) {{
    issue(id: $issue) {{ history(first: 20, after: $after) {{ {_HISTORY} }} }}
}}
"""


_DETAIL = """
query ActivityIssueDetail($issue: String!, $after: String) {
    issue(id: $issue) {
        identifier title state { name } assignee { displayName } priority
        labels(first: 50) { nodes { name } }
        project { name } cycle { name number } description url
        comments(first: 100, after: $after, orderBy: createdAt) {
            nodes { id user { displayName } createdAt body }
            pageInfo { hasNextPage endCursor }
        }
    }
}
"""


class _PollFailure(RuntimeError):
    """A failure message safe to put in a run receipt."""


class Unavailable(_PollFailure):
    """Linear rejects every query until its rate limit resets or the key is fixed."""


# Linear sends a rate limit as HTTP 429 (older responses: 400) and a bad key as 400 or
# 401, with one of these GraphQL codes.
_UNAVAILABLE_CODES = {"RATELIMITED", "AUTHENTICATION_ERROR"}


def _error_codes(payload):
    try:
        return {error["extensions"]["code"] for error in payload.get("errors") or []}
    except AttributeError, KeyError, TypeError:
        return set()


class _PollLimit(Exception):
    """Stop collecting events without failing the poll; the next poll resumes."""


class _HistoryTruncated(Exception):
    """One issue's history is longer than the page limit."""


@dataclass(frozen=True)
class _Resume:
    """Where a cut-off poll stopped. The next poll from the same cursor goes on here
    with the same window, so a busy workspace is read to the end over several polls
    and the cursor moves only once nothing in the window is left unread."""

    since: datetime
    until: datetime
    phase: str  # "issues" or "comments"
    after: str | None  # continuation cursor of the page to read next
    skip: int  # nodes of that page already handled


def _query(conn, key, query, **variables):
    conn.request(
        "POST",
        "/graphql",
        json.dumps({"query": query, "variables": variables}),
        {"Authorization": key, "Content-Type": "application/json"},
    )
    with conn.getresponse() as response:
        status, body = response.status, response.read(UPSTREAM_BYTES + 1)
    if len(body) > UPSTREAM_BYTES:
        raise DetailTooLarge
    return _query_result(status, body)


def _query_result(status, body):
    try:
        payload = json.loads(body)
    except ValueError, RecursionError:
        if status == 200:
            raise
        payload = None
    if status in (401, 429) or _error_codes(payload) & _UNAVAILABLE_CODES:
        raise Unavailable("Linear rate limit reached or API key rejected")
    if status != 200:
        raise _PollFailure("Linear HTTP request failed")
    if payload.get("errors"):
        raise _PollFailure("Linear GraphQL query failed")
    return payload["data"]


def _next(page):
    info = page["pageInfo"]
    if not info["hasNextPage"]:
        return None
    if not info["endCursor"]:
        raise _PollFailure("Linear omitted a continuation cursor")
    return info["endCursor"]


def _date(value):
    return datetime.fromisoformat(value).astimezone(UTC)


def _stamp(date):
    return date.isoformat().replace("+00:00", "Z")


def _event(issue, kind, action, record, actor, external_id, extra=None):
    url = record["url"] if kind == "comment" else issue["url"]
    return Event(
        source="linear",
        kind=kind,
        title=f"{action} {issue['identifier']} {issue['title']}",
        url=url if url.startswith("https://linear.app/") else None,
        scope=issue["team"]["key"],
        actor=(actor or {}).get("displayName"),
        occurred_at=utc_timestamp(_date(record["createdAt"])),
        external_id=external_id,
        extra={"identifier": issue["identifier"], **(extra or {})},
    )


def _assignment_action(assignee_id, assignee):
    if not assignee_id:
        return "unassigned"
    name = (assignee or {}).get("displayName")
    return f"assigned to {name}" if name else "assigned"


def _assignee_extra(issue, assignee):
    return {
        "team": issue["team"]["key"],
        "assignee": (assignee or {}).get("displayName"),
    }


def _change_events(issue, change):
    old, new = change["fromAssigneeId"], change["toAssigneeId"]
    actor = change["actor"] or {}
    if old != new:
        action = _assignment_action(new, change["toAssignee"])
        yield _event(
            issue,
            "issue_assigned",
            action,
            change,
            actor,
            f"assignee:{change['id']}",
            _assignee_extra(issue, change["toAssignee"] if new else None),
        )
    if change["toStateId"]:
        state = change["toState"] or {}
        closed = state.get("type") in ("completed", "canceled")
        kind = "issue_closed" if closed else "issue_state"
        action = (
            "closed"
            if closed
            else f"changed state to {state.get('name', 'unknown')} on"
        )
        extra = {
            "team": issue["team"]["key"],
            "state": state.get("name"),
            "state_type": state.get("type"),
            "issue_id": issue["id"],
        }
        yield _event(issue, kind, action, change, actor, f"state:{change['id']}", extra)


def _creation_events(issue, assignee_id, assignee, has_initial_history):
    creator = issue["creator"] or {}
    yield _event(
        issue,
        "issue_created",
        "created",
        issue,
        creator,
        f"created:{issue['id']}",
        {"team": issue["team"]["key"]},
    )
    if not has_initial_history and assignee_id:
        action = _assignment_action(assignee_id, assignee)
        yield _event(
            issue,
            "issue_assigned",
            action,
            issue,
            creator,
            f"initial:{issue['id']}",
            _assignee_extra(issue, assignee),
        )


def _issue_events(issue, history, since, until):
    created = _date(issue["createdAt"])
    assignee = issue["assignee"] or {}
    assignee_id = assignee.get("id")
    has_initial_history = False
    try:
        for change in history:
            when = _date(change["createdAt"])
            if when < since:
                break
            old, new = change["fromAssigneeId"], change["toAssigneeId"]
            has_initial_history |= when == created and old is None and new is not None
            if when < until:
                yield from _change_events(issue, change)
            # Rewind even changes after the watermark to recover the assignee at each
            # event.
            if old != new:
                assignee_id, assignee = old, change["fromAssignee"]
    except _HistoryTruncated:
        _LOG.warning("Linear issue history truncated")
        return
    # Creation needs a complete rewind; a truncated history skips this inference.
    if since <= created < until:
        yield from _creation_events(issue, assignee_id, assignee, has_initial_history)


def _history(issue, query):
    page = issue["history"]
    after = None
    for _ in range(_PAGE_LIMIT):
        if after is not None:
            page = query(_MORE_HISTORY, issue=issue["id"], after=after)["issue"][
                "history"
            ]
        after = _next(page)
        yield from page["nodes"]
        if after is None:
            return
    raise _HistoryTruncated


def _read(phase, query, document, variables, after, skip, handle):
    """Hand each node of a phase to `handle`, from page `after` past its first `skip`
    nodes. Returns None at the end, or (after, skip) where the page or request limit
    stopped it."""
    for _ in range(_PAGE_LIMIT):
        try:
            page = query(document, after=after, **variables)[phase]
        except _PollLimit:
            return after, skip
        nodes = page["nodes"]
        for index in range(skip, len(nodes)):
            try:
                handle(nodes[index], query)
            except _PollLimit:
                return after, index
        after, skip = _next(page), 0
        if after is None:
            return None
    return after, 0


def _budget(request):
    """`request` limited to `_REQUEST_LIMIT` calls."""
    remaining = _REQUEST_LIMIT

    def query(document, **variables):
        nonlocal remaining
        if remaining == 0:
            raise _PollLimit
        remaining -= 1
        return request(document, **variables)

    return query


def _poll(cursor, request, resume=None):
    """Every issue and comment change in every team the key sees, since the cursor.

    Returns the events, the next cursor, and where a cut-off poll stopped (None once
    the window is read to the end). A cut-off poll keeps the cursor."""
    if resume and cursor and _date(cursor) == resume.since + _OVERLAP:
        since, until = resume.since, resume.until
        phase, after, skip = resume.phase, resume.after, resume.skip
    else:
        until = datetime.now(UTC)
        since = _date(cursor) - _OVERLAP if cursor else until - timedelta(days=1)
        phase, after, skip = "issues", None, 0
    # Never cap mutable updatedAt: an edit during pagination would eject the issue.
    # Bound by creation time, page count, and the watermark on emitted issue history.
    variables = {"window": {"gte": _stamp(since)}, "until": _stamp(until)}
    events = []

    def issue(node, query):
        events.extend(_issue_events(node, _history(node, query), since, until))

    def comment(node, _query):
        if not node["issue"]:
            return  # the filter asks for issue comments; never trust it blindly
        events.append(
            _event(
                node["issue"],
                "comment",
                "commented on",
                node,
                node["user"],
                f"comment:{node['id']}",
                {"comment_id": node["id"]},
            )
        )

    phases = (("issues", _ISSUES, issue), ("comments", _COMMENTS, comment))
    for name, document, handle in phases[0 if phase == "issues" else 1 :]:
        stop = _read(name, _budget(request), document, variables, after, skip, handle)
        if stop is not None:
            _LOG.warning("Linear poll cut off at %s; the next poll resumes", name)
            kept = cursor or _stamp(since + _OVERLAP)
            return events, kept, _Resume(since, until, name, *stop)
        after, skip = None, 0
    return events, _stamp(until), None


def key(workspace: str) -> str:
    """The workspace's API key from the accounts broker (cached by the client)."""
    try:
        return accounts.token(_CLIENT, "linear", account=workspace).access_token
    except accounts.NotConnected:
        raise NotConfigured from None
    except accounts.AccountsError:
        raise _PollFailure("Linear account unavailable") from None


def key_for_url(url: str | None) -> str:
    """The API key of the workspace a `https://linear.app/<workspace>/...` URL names."""
    workspace = re.match(r"https://linear\.app/([^/#?]+)/", url or "")
    if workspace is None:
        raise NotConfigured
    return key(workspace[1])


# The connected workspaces of the last listing: a change drops every cached key, so a
# disconnected or replaced workspace's key (cached without expiry) is not used again.
_listed: tuple[str, ...] = ()


def _workspaces() -> list[str]:
    """Every connected Linear workspace, by its URL key."""
    global _listed
    try:
        listed = accounts.connections(_CLIENT)["connections"]
        names = sorted(
            {
                connection["account"]
                for connection in listed
                if connection["provider"] == "linear"
                and connection["status"] == "connected"
            }
        )
    except accounts.AccountsError, KeyError, TypeError:
        raise _PollFailure("Linear account unavailable") from None
    if tuple(names) != _listed:
        accounts.forget(_CLIENT, "linear")
        _listed = tuple(names)
    if not names:
        raise NotConfigured
    return names


def issue_detail(
    workspace: str, identifier: str, *, deadline: DetailDeadline | None = None
) -> dict | None:
    deadline = deadline or DetailDeadline()
    secret = key(workspace)
    try:
        return detail_http.run_detail(_issue_detail(identifier, secret, deadline))
    except Unavailable:
        accounts.forget(_CLIENT, "linear")
        raise
    except (
        detail_http.DetailReadFailed,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RecursionError,
    ):
        raise _PollFailure("Linear detail query failed") from None


async def _issue_detail(
    identifier: str, key: str, deadline: DetailDeadline
) -> dict | None:
    async with detail_http.client() as conn:
        cursor = None
        seen = set()
        ids = set()
        comments = []
        budget = DetailBudget()
        parent = None
        for _ in range(CONVERSATION_ITEMS // 100):
            status, body = await detail_http.read_page(
                conn,
                "POST",
                "https://api.linear.app/graphql",
                deadline=deadline,
                request_seconds=10,
                byte_limit=UPSTREAM_BYTES,
                read_error_body=True,
                headers={"Authorization": key},
                json={
                    "query": _DETAIL,
                    "variables": {"issue": identifier, "after": cursor},
                },
            )
            issue = _query_result(status, body)["issue"]
            if issue is None and parent is None:
                return None
            if not isinstance(issue, dict):
                raise TypeError
            if parent is None:
                parent = issue
                budget.add(issue["description"])
            page = issue["comments"]
            for comment in page["nodes"]:
                identity = comment["id"]
                if not isinstance(identity, str) or identity in ids:
                    raise ValueError("invalid Linear comment identity")
                ids.add(identity)
                budget.add(comment["body"], item=True)
                comments.append(comment)
            cursor = _next(page)
            if cursor is None:
                return {**parent, "comments": {"nodes": comments}}
            if not isinstance(cursor, str) or cursor in seen:
                raise ValueError("invalid Linear continuation cursor")
            seen.add(cursor)
        raise DetailTooLarge


# Where each workspace's last cut-off poll stopped (lost on restart: the next poll
# then reads the kept window again from its start).
_resume: dict[str, _Resume] = {}


def poll(cursor: str | None) -> tuple[list[Event], str]:
    """Poll every connected workspace from the same cursor; the next cursor is the
    earliest end of their windows. A failing or cut-off workspace does not stop the
    others: it keeps the cursor where it was (the store drops the repeats), and only
    its own key is forgotten when Linear rejects it. All failing fails the poll."""
    events, stamps, failure, polled = [], [], None, 0
    for workspace in _workspaces():
        try:
            found, stamp, stopped = _poll_workspace(
                cursor, key(workspace), _resume.get(workspace)
            )
        except NotConfigured:
            continue  # disconnected since the listing
        except Unavailable as exc:
            accounts.forget(_CLIENT, "linear", workspace)
            failure = exc
        except RuntimeError as exc:
            failure = exc
        else:
            events += found
            stamps.append(stamp)
            polled += 1
            if stopped is None:
                _resume.pop(workspace, None)
            else:
                _resume[workspace] = stopped
            continue
        _LOG.warning("Linear poll failed for one workspace")
        if cursor is not None:
            stamps.append(cursor)
    if not polled:
        raise failure or NotConfigured()
    return events, min(stamps)


def _poll_workspace(
    cursor: str | None, key: str, resume: _Resume | None
) -> tuple[list[Event], str, _Resume | None]:
    conn = HTTPSConnection("api.linear.app", timeout=10)
    try:
        return _poll(
            cursor,
            lambda document, **variables: _query(conn, key, document, **variables),
            resume,
        )
    except (
        OSError,
        HTTPException,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        OverflowError,
    ):
        # Never attach provider bodies, parsing errors or request headers to a run receipt.
        error = "Linear poll failed"
    finally:
        conn.close()
    raise RuntimeError(error)
