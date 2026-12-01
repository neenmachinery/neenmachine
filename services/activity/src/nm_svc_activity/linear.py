import json
import os
from datetime import UTC, datetime, timedelta
from http.client import HTTPException, HTTPSConnection

_PAGE_LIMIT = 5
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
_ISSUES = f"""
query ActivityIssues($window: DateComparator!, $after: String) {{
    issues(first: 10, after: $after, orderBy: updatedAt, includeArchived: true,
           filter: {{updatedAt: $window}}) {{
        nodes {{
            id createdAt url {_ISSUE_LABEL}
            creator {{ id displayName }} assignee {{ id displayName }}
            history(first: 20) {{ {_HISTORY} }}
        }}
        pageInfo {{ hasNextPage endCursor }}
    }}
}}
"""
_COMMENTS = f"""
query ActivityComments($window: DateComparator!, $after: String, $viewer: ID!) {{
    comments(first: 50, after: $after, orderBy: updatedAt, includeArchived: true,
             filter: {{updatedAt: $window, user: {{id: {{eq: $viewer}}}}, issue: {{null: false}}}}) {{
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


class NotConfigured(Exception):
    pass


class _PollFailure(RuntimeError):
    """A failure message safe to put in a run receipt."""


def _query(conn, key, query, **variables):
    conn.request(
        "POST",
        "/graphql",
        json.dumps({"query": query, "variables": variables}),
        {"Authorization": key, "Content-Type": "application/json"},
    )
    with conn.getresponse() as response:
        if response.status != 200:
            raise _PollFailure("Linear HTTP request failed")
        payload = json.load(response)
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


def _event(issue, kind, action, record, actor, external_id):
    url = record["url"] if kind == "comment" else issue["url"]
    return {
        "source": "linear",
        "kind": kind,
        "title": f"{action} {issue['identifier']} {issue['title']}",
        "url": url if url.startswith("https://linear.app/") else None,
        "scope": issue["team"]["key"],
        "actor": (actor or {}).get("displayName"),
        "occurred_at": _stamp(_date(record["createdAt"])),
        "external_id": external_id,
        "extra": {},
    }


def _issue_events(issue, history, since, viewer):
    creator = issue["creator"] or {}
    assigned = issue["assignee"] or {}
    assignee = assigned.get("id")
    assignee_name = assigned.get("displayName")
    for change in history:
        if _date(change["createdAt"]) < since:
            break
        old, new = change["fromAssigneeId"], change["toAssigneeId"]
        actor = change["actor"] or {}
        actor_id = actor.get("id")
        history_id = change["id"]
        if old != new and viewer in (old, new, actor_id):
            target = change["toAssignee"] or {}
            name = target.get("displayName")
            action = (
                f"assigned to {name}" if name else "assigned" if new else "unassigned"
            )
            yield _event(
                issue, "issue_assigned", action, change, actor, f"assignee:{history_id}"
            )
        if change["toStateId"] and viewer in (
            creator.get("id"),
            assignee,
            old,
            new,
            actor_id,
        ):
            state = change["toState"] or {}
            closed = state.get("type") in ("completed", "canceled")
            kind = "issue_closed" if closed else "issue_state"
            action = (
                "closed"
                if closed
                else f"changed state to {state.get('name', 'unknown')} on"
            )
            yield _event(issue, kind, action, change, actor, f"state:{history_id}")
        if old != new:
            assignee = old
            if old:
                assignee_name = (change["fromAssignee"] or {}).get("displayName")
            else:
                assignee_name = None

    if _date(issue["createdAt"]) >= since:
        issue_id = issue["id"]
        created = creator.get("id") == viewer
        if created:
            yield _event(
                issue, "issue_created", "created", issue, creator, f"created:{issue_id}"
            )
        if assignee and (assignee == viewer or created):
            action = f"assigned to {assignee_name}" if assignee_name else "assigned"
            yield _event(
                issue, "issue_assigned", action, issue, creator, f"initial:{issue_id}"
            )


def _history(issue, since, query):
    history = []
    page = issue["history"]
    for page_number in range(1, _PAGE_LIMIT + 1):
        history.extend(page["nodes"])
        after = _next(page)
        if after is None or _date(history[-1]["createdAt"]) < since:
            return history
        if page_number == _PAGE_LIMIT:
            break
        page = query(_MORE_HISTORY, issue=issue["id"], after=after)["issue"]["history"]
    raise _PollFailure("Linear issue history exceeds page limit")


def _poll(cursor, query):
    if cursor:
        since, until, pages = json.loads(cursor)
    else:
        since, until, pages = _stamp(datetime.now(UTC) - timedelta(days=1)), None, {}
    if until is None:
        # Freeze the window while paging so a busy workspace can resume without dropping rows.
        until = _stamp(datetime.now(UTC))
    viewer = query("query ActivityViewer { viewer { id } }")["viewer"]["id"]
    cutoff = _date(since)
    events = []
    for name, document in (("issues", _ISSUES), ("comments", _COMMENTS)):
        if name in pages and pages[name] is None:
            continue
        after = pages.get(name)
        variables = {"window": {"gte": since, "lt": until}}
        if name == "comments":
            variables["viewer"] = viewer
        for _ in range(_PAGE_LIMIT):
            page = query(document, after=after, **variables)[name]
            for node in page["nodes"]:
                if name == "issues":
                    events.extend(
                        _issue_events(
                            node, _history(node, cutoff, query), cutoff, viewer
                        )
                    )
                elif node["issue"] and (node["user"] or {}).get("id") == viewer:
                    events.append(
                        _event(
                            node["issue"],
                            "comment",
                            "commented on",
                            node,
                            node["user"],
                            f"comment:{node['id']}",
                        )
                    )
            after = _next(page)
            if after is None:
                break
        pages[name] = after
    if all(after is None for after in pages.values()):
        # Replay a small overlap for issues edited while paging. IDs make replay safe.
        return events, json.dumps([_stamp(_date(until) - _OVERLAP), None, {}])
    return events, json.dumps([since, until, pages])


def poll(cursor: str | None) -> tuple[list[dict], str]:
    key = os.environ.get("LINEAR_API_KEY", "").strip()
    if not key:
        raise NotConfigured
    conn = HTTPSConnection("api.linear.app", timeout=10)
    try:
        return _poll(
            cursor,
            lambda document, **variables: _query(conn, key, document, **variables),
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
