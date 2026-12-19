"""The agent's watcher writes: `watch.create`, `watch.update`, `watch.delete`,
and `watch.pause`, nm_write host actions on the watcher store (`watchers`).

The store owns the limits (MAX_WATCHERS, the pattern guard), the owner, the
version, and the times; these actions only check the params and call it. A
watcher the agent creates is `created_by=agent`. Every call is audited by
the nm_write path like any other action.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import watchers
from .registry import RegistryError

CREATE, UPDATE, DELETE, PAUSE = (
    "watch.create",
    "watch.update",
    "watch.delete",
    "watch.pause",
)
Number = Annotated[int, Field(ge=1, le=2**63 - 1)]


class _Target(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: Number
    version: Number


class UpdateParams(_Target, watchers.Spec):
    pass


class PauseParams(_Target):
    paused: bool


@dataclass(frozen=True)
class WatchWrite:
    """A validated watcher write, the counterpart of `registry.ValidatedWrite`.
    `run()` is the effect: the store's result, or `{"error": code, "detail"}`."""

    name: str
    read_after: str
    summary: str
    _effect: Callable[[], object]

    def run(self):
        try:
            value = self._effect()
        except watchers.WatcherError as exc:
            error = {"error": exc.code, "detail": str(exc)}
            if exc.code == "conflict":
                error["read_after"] = self.read_after
            return error
        return {"deleted": True} if value is None else value


def _issues(name, exc: ValidationError):
    return [
        {
            "path": ("params" + "".join(f".{p}" for p in item["loc"]))[:96],
            "message": item["msg"][:160],
        }
        for item in exc.errors(
            include_url=False, include_context=False, include_input=False
        )[:8]
    ]


def _validated(name, model, params):
    try:
        return model.model_validate(params)
    except ValidationError as exc:
        raise RegistryError("invalid_params", name, _issues(name, exc)) from None


def _spec(value: watchers.Spec):
    return value.model_dump(include={"name", "filter", "judge"})


def _create(params):
    spec = _validated(CREATE, watchers.Spec, params)
    return WatchWrite(
        CREATE,
        "watch.list",
        f"Create watcher {spec.name} ({CREATE})",
        partial(watchers.create, _spec(spec), created_by="agent"),
    )


def _update(params):
    value = _validated(UPDATE, UpdateParams, params)
    return WatchWrite(
        UPDATE,
        "watch.get",
        f"Update watcher {value.id} to {value.name} ({UPDATE})",
        partial(watchers.update, value.id, value.version, _spec(value)),
    )


def _delete(params):
    value = _validated(DELETE, _Target, params)
    return WatchWrite(
        DELETE,
        "watch.get",
        f"Delete watcher {value.id} ({DELETE})",
        partial(watchers.delete, value.id, value.version),
    )


def _pause(params):
    value = _validated(PAUSE, PauseParams, params)
    verb = "Pause" if value.paused else "Resume"
    return WatchWrite(
        PAUSE,
        "watch.get",
        f"{verb} watcher {value.id} ({PAUSE})",
        partial(watchers.pause, value.id, value.version, value.paused),
    )


@dataclass(frozen=True)
class Action:
    """One host action, shaped like the modules in `tools.HOST_ACTIONS`."""

    prepare: Callable[[object], WatchWrite]
    DESCRIPTION: str
    SCHEMA: dict


_RULES = (
    "filter: source (activity source), kinds (any when empty), match and "
    "exclude ({field: regex}; field is title, kind, url, ... or extra.<key>; "
    "at most 200 characters, no backreferences, lookarounds, or nested "
    "repeats). judge: optional {question, threshold 0..1}, asked of each "
    "filtered event; only when a filter cannot decide."
)
ACTIONS = {
    CREATE: Action(
        _create,
        f"Create a watcher on the activity stream (at most {watchers.MAX_WATCHERS}). "
        "A hit becomes an event for you. " + _RULES,
        watchers.Spec.model_json_schema(),
    ),
    UPDATE: Action(
        _update,
        "Replace a watcher's name, filter, and judge at its version "
        "(read it with watch.get). " + _RULES,
        UpdateParams.model_json_schema(),
    ),
    DELETE: Action(
        _delete,
        "Delete a watcher at its version; its hits stay.",
        _Target.model_json_schema(),
    ),
    PAUSE: Action(
        _pause,
        "Pause (paused=true) or resume (paused=false) a watcher at its version.",
        PauseParams.model_json_schema(),
    ),
}
