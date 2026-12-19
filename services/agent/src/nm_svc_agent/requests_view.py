"""Read-only view of the hosted agent's relay inbox and open attention items (NM-260 E2).

Every read goes through zeta serve on a short-lived controller connection of
its own (`projects`, `state_read_v1`); no zeta file is read directly and the
resident session's MAIN_FEATURES are unchanged. Message titles, senders, and
bodies are treated strictly as untrusted data and never logged or echoed in
errors.
"""

import re
from contextlib import asynccontextmanager

from nm_core.agent import REQUESTS_FEATURES

from .zeta_client import Problem, Rejected
from .zeta_view import bound_utf8, iso_ns, open_controller, unavailable

MESSAGE_ID = r"[0-9a-f]{32}"
_MESSAGE_ID_RE = re.compile(rf"^{MESSAGE_ID}\Z")
MAX_TITLE_BYTES = 512
MAX_SENDER_BYTES = 512
MAX_BODY_BYTES = 64 * 1024

INBOX_KINDS = frozenset({"bug_report", "change_request", "question", "info", "reply"})
INBOX_STATUSES = frozenset({"new", "claimed", "done"})
ATTENTION_KINDS = frozenset({"decision", "deferred", "answer", "decided"})
ATTENTION_STATUSES = frozenset({"open", "done"})


def refusal(exc: Rejected) -> Problem:
    """The typed problem for a zeta refusal; never zeta's message text."""
    if exc.code == -32602 and exc.safe_code in (
        "project_not_found",
        "session_not_found",
    ):
        return Problem(404, "not_found", "request item not found.")
    if exc.code == -32602:
        return Problem(422, "invalid", "zeta refused this requests read.")
    if exc.code == -32005:
        return Problem(
            503,
            "requests_unavailable",
            "requests state is temporarily unavailable. try again.",
            metadata={"retryable": True},
        )
    if exc.code in (-32004, -32009):
        return Problem(
            503,
            "requests_busy",
            "requests state is busy. try again.",
            metadata={"retryable": True},
        )
    return unavailable(False)


def _timestamp(row, key):
    value = row.get(key)
    if value is None:
        return None
    result = iso_ns(value)
    if result is None:
        raise TypeError(f"invalid {key}")
    return result


def shape_inbox_item(row):
    """Strictly shape one relay row from `state_inbox` or `state_inbox_detail`."""
    if not isinstance(row, dict):
        raise TypeError("invalid inbox row")
    if row.get("origin") != "relay":
        raise ValueError("not a relay inbox item")
    message_id = row["message_id"]
    if not isinstance(message_id, str) or not _MESSAGE_ID_RE.fullmatch(message_id):
        raise ValueError("invalid message id")
    kind = row["kind"]
    if not isinstance(kind, str) or kind not in INBOX_KINDS:
        raise ValueError("invalid inbox kind")
    status = row["status"]
    if not isinstance(status, str) or status not in INBOX_STATUSES:
        raise ValueError("invalid inbox status")
    sender = row["sender"]
    if not isinstance(sender, str):
        raise TypeError("invalid sender")
    summary = row["summary"]
    if not isinstance(summary, str):
        raise TypeError("invalid summary")
    trusted = row["trusted_assignment"]
    if type(trusted) is not bool:
        raise TypeError("invalid trusted_assignment")
    has_body = row["has_body"]
    if type(has_body) is not bool:
        raise TypeError("invalid has_body")
    bounded_sender, _ = bound_utf8(sender, MAX_SENDER_BYTES)
    bounded_title, _ = bound_utf8(summary, MAX_TITLE_BYTES)
    return {
        "id": message_id,
        "origin": "relay",
        "sender": bounded_sender,
        "kind": kind,
        "title": bounded_title,
        "created_at": _timestamp(row, "created_ns"),
        "updated_at": _timestamp(row, "updated_ns"),
        "status": status,
        "authority": "trusted_assignment" if trusted else "information",
        "has_body": has_body,
    }


def shape_inbox_detail(detail, expected_id):
    """Strictly shape one `state_inbox_detail` reply for a relay inbox item."""
    if not isinstance(detail, dict):
        raise TypeError("invalid inbox detail")
    message = detail["message"]
    if not isinstance(message, dict):
        raise TypeError("invalid inbox detail message")
    if message.get("origin") != "relay":
        raise Problem(404, "not_found", "request item not found.")
    item = shape_inbox_item(message)
    if item["id"] != expected_id:
        raise ValueError("mismatched message id")
    raw_body = detail["body"]
    if not isinstance(raw_body, str):
        raise TypeError("invalid inbox body")
    raw_truncated = detail["truncated"]
    if type(raw_truncated) is not bool:
        raise TypeError("invalid truncated flag")
    body, clipped = bound_utf8(raw_body, MAX_BODY_BYTES)
    return {
        **item,
        "body": body,
        "truncated": raw_truncated or clipped,
    }


def shape_attention_item(row):
    """Strictly shape one open row from `state_attention`."""
    if not isinstance(row, dict):
        raise TypeError("invalid attention row")
    status = row["status"]
    if not isinstance(status, str) or status not in ATTENTION_STATUSES:
        raise ValueError("invalid attention status")
    attention_id = row["attention_id"]
    if not isinstance(attention_id, str) or not attention_id:
        raise ValueError("invalid attention id")
    kind = row["kind"]
    if not isinstance(kind, str) or kind not in ATTENTION_KINDS:
        raise ValueError("invalid attention kind")
    title = row["title"]
    if not isinstance(title, str):
        raise TypeError("invalid attention title")
    requires_action = row["requires_action"]
    if type(requires_action) is not bool:
        raise TypeError("invalid requires_action")
    session_id = row.get("session_id")
    if session_id is not None and not isinstance(session_id, str):
        raise TypeError("invalid session_id")
    bounded_title, _ = bound_utf8(title, MAX_TITLE_BYTES)
    return {
        "id": attention_id,
        "kind": kind,
        "title": bounded_title,
        "requires_action": requires_action,
        "session_id": session_id,
        "created_at": _timestamp(row, "created_ns"),
        "updated_at": _timestamp(row, "updated_ns"),
    }


class Requests:
    """Read-only seam for the hosted project's relay inbox and open attention."""

    def __init__(self, path):
        self.path = path

    @asynccontextmanager
    async def _controller(self):
        async with open_controller(
            self.path,
            REQUESTS_FEATURES,
            unsupported=(
                "requests_unsupported",
                "this engine cannot show requests.",
            ),
            refusal=refusal,
            not_found_detail="request item not found.",
            no_project=("requests_no_project", "the agent has no project yet."),
        ) as zeta:
            yield zeta

    async def overview(self):
        async with self._controller() as zeta:
            project = await zeta.project()
            raw_inbox = await zeta.state_pages("state_inbox", project_id=project)
            raw_attention = await zeta.state_pages(
                "state_attention", project_id=project, status="open"
            )
            inbox = []
            for row in raw_inbox:
                if not isinstance(row, dict):
                    raise TypeError("invalid inbox row")
                if row.get("origin") != "relay":
                    continue
                inbox.append(shape_inbox_item(row))
            attention = []
            for row in raw_attention:
                if not isinstance(row, dict):
                    raise TypeError("invalid attention row")
                if row.get("status") == "done":
                    continue
                attention.append(shape_attention_item(row))
            return {
                "project_id": project,
                "inbox": inbox,
                "attention": attention,
            }

    async def inbox_detail(self, message_id):
        async with self._controller() as zeta:
            project = await zeta.project()
            detail = await zeta.call(
                "state_inbox_detail",
                missing=True,
                project_id=project,
                message_id=message_id,
            )
            return shape_inbox_detail(detail, message_id)
