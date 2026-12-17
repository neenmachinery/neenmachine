"""Read one bounded Tasks ticket snapshot for an Activity event."""

import re
from typing import Literal

from nm_core.detail_limits import (
    CONTEXT_BYTES,
    CONVERSATION_ITEMS,
    DetailBudget,
    DetailDeadline,
    DetailTooLarge,
)
from nm_core.manifest import LOOPBACK, load_manifest
from pydantic import BaseModel, Field

from . import detail_http
from .neenmachine import _TASKS_MANIFEST

Status = Literal["backlog", "todo", "in_progress", "done", "canceled"]


class _Project(BaseModel):
    id: str
    key: str = Field(pattern=r"^[A-Z][A-Z0-9]{1,9}$")
    name: str


class _Arc(BaseModel):
    id: str
    title: str
    status: Literal["planned", "active", "done", "canceled"]


class _Ticket(BaseModel):
    key: str = Field(pattern=r"^[A-Z][A-Z0-9]{1,9}-[1-9][0-9]{0,18}$")
    title: str
    status: Status
    priority: Literal["none", "low", "medium", "high", "urgent"]
    project: _Project
    arc: _Arc | None
    body: str


class _Author(BaseModel):
    name: str
    login: str | None


class _Comment(BaseModel):
    id: str
    author: _Author
    created_at: str
    body: str
    event: bool


class _Context(BaseModel):
    kind: Literal["ticket_created", "ticket_status_changed", "ticket_commented"]
    ticket: _Ticket
    before_status: Status | None
    after_status: Status | None
    comment_id: str | None
    comments: list[_Comment] = Field(max_length=CONVERSATION_ITEMS)


class TicketMissing(Exception):
    pass


async def _read_context(url: str, deadline: DetailDeadline) -> tuple[int, bytearray]:
    async with detail_http.client() as conn:
        # JSON escapes can take up to six bytes per input byte, plus metadata.
        return await detail_http.read_page(
            conn,
            "GET",
            url,
            deadline=deadline,
            request_seconds=5,
            byte_limit=CONTEXT_BYTES,
        )


def resolve(event: dict, *, deadline: DetailDeadline) -> dict:
    match = re.fullmatch(r"task_event:([1-9][0-9]{0,18})", event["external_id"])
    if not match or int(match[1]) >= 2**63:
        raise ValueError("invalid tasks sequence")
    manifest = load_manifest(_TASKS_MANIFEST)
    status, data = detail_http.run_detail(
        _read_context(
            f"http://{LOOPBACK}:{manifest.port}{manifest.route}/api/events/{match[1]}/context",
            deadline,
        )
    )
    if status == 404:
        raise TicketMissing
    if status == 413:
        raise DetailTooLarge
    if status != 200:
        raise ValueError("tasks context request failed")
    context = _Context.model_validate_json(data, strict=True)
    ticket = context.ticket
    url = f"{manifest.route}?view=tickets&project={ticket.project.key}&id={ticket.key}"
    if (
        context.kind != event["kind"]
        or url != event["url"]
        or [c.id for c in context.comments if c.event]
        != ([context.comment_id] if context.comment_id is not None else [])
    ):
        raise ValueError("invalid tasks context")
    budget = DetailBudget()
    budget.add(ticket.body)
    for comment in context.comments:
        budget.add(comment.body, item=True)
    if context.kind == "ticket_status_changed" and context.after_status is not None:
        change = {
            "type": "status",
            "before": context.before_status,
            "after": context.after_status,
        }
    elif context.kind == "ticket_commented" and context.comment_id is not None:
        change = {"type": "comment", "comment_id": context.comment_id}
    else:
        change = {
            "type": "other",
            "label": {
                "ticket_created": "Ticket created",
                "ticket_status_changed": "Status changed",
                "ticket_commented": "Comment added",
            }[context.kind],
        }
    return {
        "type": "neenmachine_ticket",
        "url": url,
        "ticket": ticket.model_dump(),
        "change": change,
        "comments": [comment.model_dump() for comment in context.comments],
    }
