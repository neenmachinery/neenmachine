"""`message`: the one way the hosted agent texts the operator.

A top-level tool of the `nm` MCP server (zeta shows it as `nm__message`),
callable from any turn: a text, web, wake, host-event, or proactive turn. The
recipient is fixed: the iMessage adapter's one verified direct chat. Each call
commits one outbox row in the call (`MainThread.add_message`), audited by the
runner's write path; nothing else the agent writes is ever texted.

`reply_to` is an event id from the host context of a text event: the message
shows as an iMessage reply to that text. Each attachment is `media.store`d
first, with the same checks and limits as before; a refused one refuses the
whole call, so no partial row is written.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .main_thread import MAX_MESSAGE_CHARS
from .media import AttachParams
from .registry import RegistryError

NAME = "message"
# The iMessage channel's enable flag: only the exact value `true` enables it.
ENABLED_ENV = "NM_AGENT_IMESSAGE_ENABLED"
MAX_ATTACHMENTS = 10
DESCRIPTION = (
    "Text the operator on their phone (iMessage). This is the only thing they "
    "see there: your replies in a turn are not texted. Plain text. Optional "
    "reply_to: the event_id of a text from its host context, to reply to that "
    "text. Optional attachments: each exactly one of artifact_id or path (a "
    "file under the agent workspace or data directory, at most 25 MB: JPEG, "
    "PNG, GIF, HEIC, WebP, PDF, CSV, plain text, vCard, or iCalendar), sent "
    "after the text."
)
_ATTACHMENT = {
    "type": "object",
    "properties": {
        "artifact_id": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{1,100}$"},
        "path": {"type": "string", "minLength": 1, "maxLength": 4096},
    },
    "additionalProperties": False,
    "description": "Exactly one of artifact_id or path.",
}
SCHEMA = {
    "type": "object",
    "properties": {
        "text": {"type": "string", "minLength": 1, "maxLength": MAX_MESSAGE_CHARS},
        "attachments": {
            "type": "array",
            "items": _ATTACHMENT,
            "maxItems": MAX_ATTACHMENTS,
        },
        "reply_to": {"type": "string", "minLength": 1, "maxLength": 64},
    },
    "required": ["text"],
    "additionalProperties": False,
}


class MessageParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    # Its length is checked by the audited write (`text_refusal`).
    text: str
    attachments: Annotated[list[AttachParams], Field(max_length=MAX_ATTACHMENTS)] = []
    reply_to: Annotated[str, Field(min_length=1, max_length=64)] | None = None


@dataclass(frozen=True)
class Message:
    """A validated message, the counterpart of `registry.ValidatedWrite`."""

    params: MessageParams
    name: str = NAME
    read_after: str = "artifacts.list"
    # The audit summary: fixed text, never the message, a path, or a file.
    summary: str = "Text the operator (message)"


def prepare(arguments) -> Message:
    try:
        params = MessageParams.model_validate(arguments)
    except ValidationError as exc:
        issues = [
            {
                "path": ("arguments" + "".join(f".{p}" for p in item["loc"]))[:96],
                "message": item["msg"][:160],
            }
            for item in exc.errors(
                include_url=False, include_context=False, include_input=False
            )[:8]
        ]
        raise RegistryError("invalid_params", NAME, issues) from None
    return Message(params)


def text_refusal(text: str) -> str | None:
    """The error code of a text that cannot be sent, else None."""
    if not text.strip():
        return "empty_text"
    if len(text) > MAX_MESSAGE_CHARS:
        return "text_too_long"
    return None
