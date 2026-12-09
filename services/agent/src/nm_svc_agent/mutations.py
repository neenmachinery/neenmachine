"""Precisely scoped write tools. Domain services remain the write authority."""

import hashlib
import json
from dataclasses import dataclass
from http.client import HTTPException
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from .relay import NOT_ENROLLED, request

Id = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,100}$")]
Version = Annotated[int, Field(ge=1, le=2**63 - 1)]
Text = Annotated[str, Field(min_length=1, max_length=4000)]
Title = Annotated[str, Field(min_length=1, max_length=200)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Target(Input):
    id: Id


class Comment(Target):
    body: Text


class Link(Input):
    url: Annotated[str, Field(min_length=1, max_length=2000)]
    title: Title | Literal[""] = ""

    @field_validator("url")
    @classmethod
    def web_url(cls, value):
        parsed = urlsplit(value)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or any(ch.isspace() for ch in value)
        ):
            raise ValueError("expected http or https URL")
        return value


class TicketPatch(Target):
    version: Version
    title: Title | None = None
    body: Annotated[str, Field(max_length=4000)] | None = None
    status: Literal["backlog", "todo", "in_progress", "done", "canceled"] | None = None
    priority: Literal["none", "low", "medium", "high", "urgent"] | None = None
    labels: (
        Annotated[
            list[Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")]],
            Field(max_length=20),
        ]
        | None
    ) = None
    links: Annotated[list[Link], Field(max_length=20)] | None = None
    arc_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")] | None = None

    @model_validator(mode="after")
    def changes(self):
        fields = self.model_fields_set - {"id", "version"}
        if not fields or any(getattr(self, k) is None for k in fields - {"arc_id"}):
            raise ValueError("expected a ticket change")
        return self


class ArtifactTrash(Target):
    kind: Literal["files", "folders"]


class PageSource(Target):
    source: Literal["artifact", "folder"]


class PagePublish(PageSource):
    title: Title | None = None


class PageUpdate(PageSource):
    page_id: Id
    version: Version
    note: Annotated[str, Field(min_length=1, max_length=500)] | None = None


class DeleteElement(Target):
    op: Literal["delete"]
    if_revision: Version


class EditText(Target):
    op: Literal["edit_text"]
    if_revision: Version
    text: Text


class Restyle(Target):
    op: Literal["restyle"]
    if_revision: Version
    role: Literal["heading", "primary", "note", "decision", "risk", "muted"]


class BoardApply(Target):
    operations: Annotated[
        list[DeleteElement | EditText | Restyle], Field(min_length=1, max_length=8)
    ]


class BoardUndo(Target):
    operation_id: Id


class RelaySend(Input):
    to: Annotated[
        str,
        Field(pattern=r"^[a-z0-9-]{1,32}/[A-Za-z0-9_.-]{1,128}/[A-Za-z0-9_-]{1,32}$"),
    ]
    kind: Literal["bug_report", "change_request", "question", "info", "reply"]
    title: Title
    body: Text
    in_reply_to: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")] | None = None


@dataclass(frozen=True)
class Mutation:
    model: type[Input]
    service: str
    action: str
    kind: str
    read: str
    undo: str | None = None

    def schema(self):
        return self.model.model_json_schema()

    def validate(self, args):
        if type(args) is not dict:
            raise ValueError("expected object")
        # Reject values that cannot be safely stored or sent as UTF-8.
        json.dumps(args, ensure_ascii=False, allow_nan=False).encode()
        return self.model.model_validate(args).model_dump(exclude_unset=True)

    def render(self, args):
        target = args.get("page_id") or args.get("to") or args["id"]
        body = args.get("body") if self.model in (Comment, RelaySend) else None
        fields = dict(args)
        if target == fields.get("id"):
            fields.pop("id")
        for k in ("page_id", "to"):
            fields.pop(k, None)
        if body is not None:
            fields.pop("body")
        changes = [
            {
                "field": k,
                "before": None,
                "after": v
                if isinstance(v, str)
                else json.dumps(v, ensure_ascii=False, sort_keys=True),
            }
            for k, v in fields.items()
        ]
        return {
            "action": self.action,
            "target": {"kind": self.kind, "id": target, "label": target},
            "body": body,
            "changes": changes or None,
            "reversible": self.undo is not None,
            "undo": self.undo,
        }


MUTATIONS = {
    "tasks_comment": Mutation(
        Comment, "tasks", "Add ticket comment", "ticket", "tasks_comments"
    ),
    "tasks_edit": Mutation(
        TicketPatch, "tasks", "Edit ticket", "ticket", "tasks_ticket"
    ),
    "artifacts_trash": Mutation(
        ArtifactTrash,
        "artifacts",
        "Move artifact to trash",
        "artifact",
        "artifacts_trash_list",
        "Restore the item from trash.",
    ),
    "artifacts_restore": Mutation(
        Target,
        "artifacts",
        "Restore artifact from trash",
        "trash entry",
        "artifacts_trash_list",
        "Move the restored item back to trash.",
    ),
    "board_apply": Mutation(
        BoardApply,
        "board",
        "Apply board operations",
        "board",
        "board_scene",
        "Undo this batch in board history.",
    ),
    "board_undo": Mutation(
        BoardUndo, "board", "Undo board operation", "board", "board_history"
    ),
    "pages_publish": Mutation(
        PagePublish,
        "artifacts",
        "Publish page from source",
        "page source",
        "pages_list",
    ),
    "pages_update": Mutation(
        PageUpdate,
        "artifacts",
        "Replace published page from source",
        "page",
        "pages_show",
        "Restore the previous version in page history.",
    ),
    "relay_send": Mutation(
        RelaySend, "relay", "Send relay message", "relay address", "relay_addresses"
    ),
}


def digest(args):
    return hashlib.sha256(
        json.dumps(args, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def execute(manifest, relay, name, args, approval_id):
    args = dict(args)
    id = args.pop("id", None)
    method = "POST"
    bearer = None
    try:
        match name:
            case "tasks_comment":
                path = f"/tickets/{id}/comments"
            case "tasks_edit":
                method, path = "PATCH", f"/tickets/{id}"
            case "artifacts_trash":
                method, path = "DELETE", f"/{args.pop('kind')}/{id}"
            case "artifacts_restore":
                path = f"/trash/{id}/restore"
            case "board_apply" | "board_undo":
                # Board's agent endpoint requires an ephemeral presence owned by the caller.
                prefix = f"/boards/{id}"
                status, presence = request(
                    manifest,
                    "POST",
                    prefix + "/presence",
                    {"status": MUTATIONS[name].action},
                    author=True,
                )
                if (
                    status != 201
                    or not isinstance(presence, dict)
                    or not isinstance(presence.get("presence_id"), str)
                ):
                    return "failed", {}
                args["presence_id"] = presence["presence_id"]
                if name == "board_apply":
                    path = prefix + "/apply"
                    args["summary"] = "Apply approved board operations"
                else:
                    path = prefix + f"/operations/{args.pop('operation_id')}/undo"
            case "pages_publish" | "pages_update":
                path = "/pages"
                if name == "pages_update":
                    method = "PUT"
                    path += "/" + args.pop("page_id")
                    status, current = request(manifest, "GET", path)
                    if status != 200:
                        return "failed", {}
                    # The existing PUT API has no atomic compare-and-set.
                    if not isinstance(current, dict) or current.get(
                        "version"
                    ) != args.pop("version"):
                        return "stale", {}
                source = args.pop("source")
                args[f"{source}_id"] = id
                path += f"/from-{source}"
            case "relay_send":
                bearer = relay.token()
                if bearer is None:
                    return "not_enrolled", NOT_ENROLLED
                path = "/send"
                args["id"] = approval_id
            case _:
                raise ValueError("unknown mutation")
        status, result = request(
            manifest, method, path, args or None, bearer, author=True
        )
        if 200 <= status < 300:
            return "done", result if isinstance(result, dict) else {}
        if status == 409:
            return "stale", {}
        return ("unknown" if status >= 500 else "failed"), {}
    except OSError, HTTPException, ValueError:
        return "unknown", {}
