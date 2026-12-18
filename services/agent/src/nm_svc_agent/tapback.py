"""`reply.react`: a tapback on the text that started the active iMessage event.

The model names only the reaction. The host binds it to the active event, and
the event's own Linq message is the target: the model never supplies an id. The
turn projection places it in the transcript and the outbox in turn order, like
`reply.attach` (`main_thread`); the iMessage adapter sends it (`imessage`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from .registry import RegistryError

REACT = "reply.react"
# The external message id of an event a sender's tapback started: it names no
# Linq message, so there is no text to react to.
EVENT_PREFIX = "tapback-"
# The built-in iMessage tapbacks (Linq `POST /v3/messages/{id}/reactions`).
TYPES = ("love", "like", "dislike", "laugh", "emphasize", "question")
DESCRIPTION = (
    "React with an iMessage tapback to the text you are answering now. Only for "
    "an event that came as a text, not as a tapback. A tapback alone is a fine silent ack or 'done'."
)
SCHEMA = {
    "type": "object",
    "properties": {"reaction": {"type": "string", "enum": list(TYPES)}},
    "required": ["reaction"],
    "additionalProperties": False,
}


class ReactParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    reaction: Literal[TYPES]


@dataclass(frozen=True)
class React:
    """A validated reply.react, the counterpart of `registry.ValidatedWrite`."""

    params: ReactParams
    name: str = REACT
    read_after: str = ""
    summary: str = f"React to the text being answered ({REACT})"


def prepare(params) -> React:
    try:
        return React(ReactParams.model_validate(params))
    except ValidationError as exc:
        issues = [
            {
                "path": ("params" + "".join(f".{p}" for p in item["loc"]))[:96],
                "message": item["msg"][:160],
            }
            for item in exc.errors(
                include_url=False, include_context=False, include_input=False
            )[:8]
        ]
        raise RegistryError("invalid_params", REACT, issues) from None
