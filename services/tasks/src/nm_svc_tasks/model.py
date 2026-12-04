"""Tasks request validation and domain errors."""

import base64
import binascii
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Annotated, ClassVar, Literal, get_args
from urllib.parse import parse_qsl, quote_plus, urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

Status = Literal["backlog", "todo", "in_progress", "done", "canceled"]
Priority = Literal["none", "low", "medium", "high", "urgent"]
ArcStatus = Literal["planned", "active", "done", "canceled"]
STATUSES = get_args(Status)
PRIORITIES = get_args(Priority)
ARC_STATUSES = get_args(ArcStatus)
MAX_INTEGER = 2**63 - 1
# One /changes page, the tickets ?id= filter, and one bulk edit share this bound, so a full bulk
# edit emits at most one change page and its tickets fit one membership query.
PAGE_LIMIT = 200


class TaskError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        detail: str,
        current: dict | None = None,
        items: list[dict] | None = None,
    ):
        super().__init__(detail)
        self.status = status
        self.body = {"code": code, "detail": detail}
        if items is not None:
            self.body["items"] = items
        elif status == 409:
            self.body["current"] = current


@dataclass(frozen=True)
class Author:
    name: str
    login: str | None = None


def _byte_limit(limit: int):
    def check(value: str) -> str:
        if len(value.encode("utf-8")) > limit:
            raise ValueError(f"must be at most {limit} UTF-8 bytes")
        return value

    return check


def _url(value: str) -> str:
    error = "must be an absolute https:// URL or a local path beginning with /"
    if "\\" in value or any(c.isspace() or not c.isprintable() for c in value):
        raise ValueError(error)
    if value.startswith("/") and not value.startswith("//"):
        return value
    try:
        parts = urlsplit(value)
        if parts.scheme == "https" and parts.hostname:
            return value
    except ValueError:
        pass
    raise ValueError(error)


Title = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]
Description = Annotated[str, Field(max_length=20_000)]
Body = Annotated[str, AfterValidator(_byte_limit(1024**2))]
Label = Annotated[
    str, StringConstraints(strip_whitespace=True, pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
]
Version = Annotated[int, Field(ge=1, le=MAX_INTEGER)]
ArcId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Patch(Payload):
    nullable_fields: ClassVar[frozenset[str]] = frozenset()

    @model_validator(mode="before")
    @classmethod
    def validate_patch(cls, data):
        if isinstance(data, dict):
            for field, value in data.items():
                if value is None and field not in cls.nullable_fields:
                    raise ValueError(f"{field} must not be null")
            if not data.keys() - {"version", "updated_at"}:
                raise ValueError("supply at least one mutable field")
        return data


class ProjectCreate(Payload):
    key: Annotated[
        str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Z][A-Z0-9]{1,9}$")
    ]
    name: Title
    description: Description = ""


class ProjectPatch(Patch):
    version: Version
    name: Title | None = None
    description: Description | None = None
    archived: bool | None = None

    @model_validator(mode="before")
    @classmethod
    def immutable_key(cls, data):
        if isinstance(data, dict) and "key" in data:
            raise ValueError(
                "project key cannot be changed; create a new project if a different key is required."
            )
        return data


class Link(Payload):
    url: Annotated[str, StringConstraints(strip_whitespace=True), AfterValidator(_url)]
    title: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ""


Labels = Annotated[list[Label], Field(max_length=20)]


def _unique_urls(links: list[Link]) -> list[Link]:
    if len({link.url for link in links}) != len(links):
        raise ValueError("link URLs must be distinct")
    return links


Links = Annotated[list[Link], Field(max_length=20), AfterValidator(_unique_urls)]


class ArcCreate(Payload):
    title: Title
    description: Description = ""
    status: ArcStatus = "planned"


class ArcPatch(Patch):
    version: Version
    title: Title | None = None
    description: Description | None = None
    status: ArcStatus | None = None


class TicketCreate(Payload):
    title: Title
    body: Body = ""
    status: Status = "backlog"
    priority: Priority = "none"
    labels: Labels = Field(default_factory=list)
    links: Links = Field(default_factory=list)
    arc_id: ArcId | None = None


class TicketPatch(Patch):
    nullable_fields = frozenset({"arc_id"})

    version: Version
    title: Title | None = None
    body: Body | None = None
    status: Status | None = None
    priority: Priority | None = None
    labels: Labels | None = None
    links: Links | None = None
    arc_id: ArcId | None = None


class BulkTicket(Payload):
    key: Annotated[
        str, StringConstraints(strip_whitespace=True, to_upper=True, max_length=40)
    ]
    version: Version


NonEmptyLabels = Annotated[list[Label], Field(min_length=1, max_length=20)]


class BulkTicketChanges(Patch):
    nullable_fields = frozenset({"arc_id"})

    status: Status | None = None
    priority: Priority | None = None
    arc_id: ArcId | None = None
    add_labels: NonEmptyLabels | None = None
    remove_labels: NonEmptyLabels | None = None

    @model_validator(mode="after")
    def disjoint_labels(self):
        if set(self.add_labels or ()) & set(self.remove_labels or ()):
            raise ValueError("a label cannot be both added and removed")
        return self


def _unique_keys(tickets: list[BulkTicket]) -> list[BulkTicket]:
    if len({ticket.key for ticket in tickets}) != len(tickets):
        raise ValueError("ticket keys must be distinct")
    return tickets


class TicketBulkEdit(Payload):
    """The same changes for every listed ticket, each guarded by the version the client read."""

    tickets: Annotated[
        list[BulkTicket],
        Field(min_length=1, max_length=PAGE_LIMIT),
        AfterValidator(_unique_keys),
    ]
    changes: BulkTicketChanges


class DocCreate(Payload):
    title: Title
    body: Body = ""


class DocPatch(Patch):
    updated_at: str
    title: Title | None = None
    body: Body | None = None


class CommentCreate(Payload):
    body: Annotated[str, AfterValidator(_byte_limit(64 * 1024))]


def _distinct_in(order=None):
    def canonical(values: list[str]) -> list[str]:
        return sorted(set(values), key=order.index if order else None)

    return canonical


def _view_name(value: str) -> str:
    value = unicodedata.normalize("NFC", value)
    if not value.isprintable() or re.fullmatch(r"[0-9a-f]{32}", value):
        raise ValueError("must be printable text that is not a 32-character view ID")
    return value


def view_name_key(name: str) -> str:
    """The identity of a view name: names that differ only in case or Unicode form collide."""
    return unicodedata.normalize("NFC", name.strip()).casefold()


# Code-defined views of the ticket list; a saved view cannot take their names.
BUILT_IN_VIEWS = frozenset({"active", "history"})
ViewName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=100),
    AfterValidator(_view_name),
]


class ViewFilter(Payload):
    """A saved view's ticket filter. Each field is the ticket list query parameter of that name;
    cursor, limit and id are paging, not filters."""

    project: (
        Annotated[
            str,
            StringConstraints(
                strip_whitespace=True,
                to_upper=True,
                pattern=r"^[A-Za-z][A-Za-z0-9]{1,9}$",
            ),
        ]
        | None
    ) = None
    status: Annotated[list[Status], AfterValidator(_distinct_in(STATUSES))] = []
    priority: Annotated[list[Priority], AfterValidator(_distinct_in(PRIORITIES))] = []
    label: Annotated[Labels, AfterValidator(_distinct_in())] = []
    arc: ArcId | Literal["none"] | None = None
    q: Annotated[str, Field(max_length=256)] = ""
    view: Literal["active", "history"] | None = None

    def canonical(self) -> str:
        """The stored form: only the set fields, sorted keys, no whitespace."""
        return json.dumps(
            self.model_dump(exclude_defaults=True),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )

    def _pairs(self) -> list[tuple[str, str]]:
        # The order and comma lists of the /tasks page's ticket list request.
        pairs = [("project", self.project)] if self.project else []
        for field in ("status", "priority"):
            if values := getattr(self, field):
                pairs.append((field, ",".join(values)))
        pairs.extend(("label", label) for label in self.label)
        return pairs + [(f, getattr(self, f)) for f in ("arc", "q") if getattr(self, f)]

    def list_query(self) -> str:
        """The GET /tasks/api/tickets query string that lists this view's tickets."""
        return _form(self._pairs() + ([("view", self.view)] if self.view else []))

    def url(self) -> str:
        """The /tasks page URL of this view. Its `view` names the page's ticket list:
        `tickets` lists every ticket, `active` and `history` are the built-in horizons."""
        return "/tasks?" + _form([("view", self.view or "tickets"), *self._pairs()])

    @classmethod
    def from_url(cls, url: str) -> "ViewFilter":
        """The filter of a /tasks ticket list URL that `url()` wrote. Unknown parameters fail."""
        parts = urlsplit(url)
        if parts.scheme or parts.netloc or parts.path != "/tasks" or parts.fragment:
            raise ValueError("expected a /tasks URL")
        fields: dict = {}
        for name, value in parse_qsl(parts.query, strict_parsing=True):
            if name == "label":
                fields.setdefault(name, []).append(value)
            elif name in fields:
                raise ValueError(f"{name} appears more than once")
            else:
                fields[name] = (
                    value.split(",") if name in ("status", "priority") else value
                )
        if fields.get("view") == "tickets":
            del fields["view"]
        return cls.model_validate(fields)


def _form(pairs: list[tuple[str, str]]) -> str:
    # application/x-www-form-urlencoded as the browser's URLSearchParams writes it ('~' escaped, '*' kept).
    def encode(text):
        return quote_plus(text, safe="*").replace("~", "%7E")

    return "&".join(f"{encode(name)}={encode(value)}" for name, value in pairs)


class ViewCreate(Payload):
    name: ViewName
    filter: ViewFilter = Field(default_factory=ViewFilter)


class ViewPatch(Patch):
    version: Version
    name: ViewName | None = None
    filter: ViewFilter | None = None


def event_cursor(value: str) -> int:
    digits = value.lstrip("0") or "0"
    if (
        re.fullmatch(r"[0-9]+", value)
        and len(digits) <= 19
        and int(digits) <= MAX_INTEGER
    ):
        return int(digits)
    raise TaskError(
        400, "bad_cursor", f"after must be an integer from 0 to {MAX_INTEGER}."
    )


_STAMP = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z"
_TICKET_CURSOR = re.compile(rf"([0-9]) ([0-9]) ({_STAMP}) ([0-9a-f]{{32}}) ({_STAMP})")


def ticket_cursor(
    status_key: int, priority_key: int, created_at: str, ticket_id: str, cutoff: str
) -> str:
    """The opaque queue position after one ticket, with the view horizon of the first page."""
    raw = f"{status_key} {priority_key} {created_at} {ticket_id} {cutoff}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def read_ticket_cursor(value: str) -> tuple[int, int, str, str, str]:
    try:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
            raise ValueError
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode()
        if match := _TICKET_CURSOR.fullmatch(raw):
            return int(match[1]), int(match[2]), match[3], match[4], match[5]
    except (ValueError, binascii.Error):
        pass
    raise TaskError(
        400,
        "bad_cursor",
        "cursor is not a ticket list cursor: pass next_cursor from the previous page.",
    )
