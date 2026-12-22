"""Strict board request models and stable domain errors."""

from dataclasses import dataclass
from typing import Annotated, Any
from unicodedata import category

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

MAX_INTEGER = 2**63 - 1
Title = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]


class BoardError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        detail: str,
        current: dict | None = None,
        *,
        fields: dict[str, Any] | None = None,
    ):
        super().__init__(detail)
        self.status = status
        self.body: dict[str, Any] = {"code": code, "detail": detail}
        if current is not None:
            self.body["current"] = current
        if fields is not None:
            self.body.update(fields)


@dataclass(frozen=True)
class Author:
    name: str
    login: str | None = None
    kind: str = "human"


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class BoardTitle(Payload):
    title: Title

    @field_validator("title")
    @classmethod
    def title_bytes(cls, value: str) -> str:
        try:
            size = len(value.encode())
        except UnicodeEncodeError as exc:
            raise ValueError("must be valid Unicode") from exc
        if size > 800:
            raise ValueError("must be at most 800 UTF-8 bytes")
        if any(category(char) in {"Cc", "Cf", "Cs"} for char in value):
            raise ValueError("must not contain control or format characters")
        return value


class Undo(Payload):
    presence_id: str | None = None


class Apply(Undo):
    operations: Any
    summary: Any


class Target(Payload):
    x: float
    y: float


class PresenceMetadata(Payload):
    status: str
    focus: Annotated[list[str], Field(max_length=1000)] = Field(default_factory=list)
    target: Target | None = None

    @field_validator("status")
    @classmethod
    def printable_status(cls, value: str) -> str:
        if not value.strip() or not value.isprintable() or len(value.encode()) > 500:
            raise ValueError("must be printable text of 1–500 UTF-8 bytes")
        return value
