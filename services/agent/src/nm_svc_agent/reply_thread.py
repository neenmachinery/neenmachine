"""`reply.thread`: thread this turn's texts to the text that started it.

The model gives no parameters and never an id. The host marks the active
iMessage event, and every text and file the adapter sends for that event from
then on carries Linq `reply_to` with the event's own message id (`main_thread`,
`imessage`). Marking twice is the same as once; a restart keeps the mark.
"""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, ValidationError

from .registry import RegistryError

THREAD = "reply.thread"
DESCRIPTION = (
    "Show the texts of this reply as an iMessage reply to the text you are "
    "answering now, so it is clear which message they answer. No params. Only "
    "for an event that came by text."
)
SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}


class ThreadParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


@dataclass(frozen=True)
class Thread:
    """A validated reply.thread, the counterpart of `registry.ValidatedWrite`."""

    params: ThreadParams
    name: str = THREAD
    read_after: str = ""
    summary: str = f"Thread the reply to the text being answered ({THREAD})"


def prepare(params) -> Thread:
    try:
        return Thread(ThreadParams.model_validate(params))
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
        raise RegistryError("invalid_params", THREAD, issues) from None
