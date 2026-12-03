"""Strict board request models and stable domain errors."""

from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

MAX_INTEGER = 2**63 - 1
Version = Annotated[int, Field(ge=1, le=MAX_INTEGER)]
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


class BoardCreate(Payload):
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
        return value


class HumanSave(Payload):
    version: Version
    elements: Annotated[list[dict[str, Any]], Field(max_length=1000)]


class VersionRequest(Payload):
    version: Version


Summary = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
]


class ApplyStructure(Payload):
    version: Version
    turn_id: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    structure_text: Annotated[str, StringConstraints(max_length=262144)]
    summary: Summary

    @field_validator("structure_text")
    @classmethod
    def structure_bytes(cls, value: str) -> str:
        try:
            size = len(value.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise ValueError("must be valid Unicode") from exc
        if size > 262144:
            raise ValueError("must be at most 262144 UTF-8 bytes")
        return value

    @field_validator("summary")
    @classmethod
    def summary_bytes(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 2000:
            raise ValueError("must be at most 2000 UTF-8 bytes")
        return value


class FinishTurn(Payload):
    version: Version
    summary: Summary

    @field_validator("summary")
    @classmethod
    def summary_bytes(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 2000:
            raise ValueError("must be at most 2000 UTF-8 bytes")
        return value
