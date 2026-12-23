"""Strict timeline models, validation, cursor encoding, and domain errors."""

import base64
import binascii
import re
import unicodedata
from dataclasses import dataclass
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

MAX_INTEGER = 2**63 - 1
MAX_PROFILES = 200
DEFAULT_POST_LIMIT = 20
MAX_POST_LIMIT = 50
MAX_REPLIES = 100
MAX_HANDLE_LEN = 30
MAX_DISPLAY_NAME_LEN = 80
MAX_BIO_LEN = 160
MAX_BODY_LEN = 280
MAX_RAW_TEXT_LEN = 4096
MAX_LINKS = 4
MAX_URL_LEN = 2048
MAX_MEDIA = 4
MAX_ALT_LEN = 500
MAX_ACTIVITY_METADATA_BYTES = 20_480

HANDLE_RE = re.compile(r"^[a-z0-9_]{1,30}$", re.ASCII)
HEX32_RE = re.compile(r"^[0-9a-f]{32}$", re.ASCII)
UTC_STAMP_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z$",
    re.ASCII,
)
_CURSOR_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$", re.ASCII)
_CURSOR_RAW_RE = re.compile(r"^v1:([1-9][0-9]{0,18})$", re.ASCII)
_DISALLOWED_UNICODE = frozenset(("Cc", "Cf", "Cs", "Zl", "Zp"))


@dataclass(frozen=True)
class Author:
    name: str
    login: str | None = None


class TimelineError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        detail: str,
        current: dict | None = None,
    ):
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail
        self.body: dict[str, object] = {"code": code, "detail": detail}
        if status == 409 and current is not None:
            self.body["current"] = current


class SchemaError(TimelineError):
    """A startup or schema check failure with a fixed, data-free 503 diagnostic."""

    def __init__(self, detail: str):
        super().__init__(503, "timeline_schema_error", detail)


def validate_handle(value: str) -> str:
    if not isinstance(value, str) or not HANDLE_RE.fullmatch(value):
        raise TimelineError(
            422,
            "invalid_handle",
            "handle must be 1 to 30 lowercase ASCII letters, digits, or underscores.",
        )
    return value


def validate_post_id(value: str) -> str:
    if not isinstance(value, str) or not HEX32_RE.fullmatch(value):
        raise TimelineError(
            422,
            "invalid_post_id",
            "post id must be 32 lowercase hexadecimal characters.",
        )
    return value


def encode_post_cursor(seq: int) -> str:
    """Encode an internal positive post sequence number as an opaque cursor."""
    if type(seq) is not int or not 1 <= seq <= MAX_INTEGER:
        raise ValueError("post sequence must be a positive 64-bit integer")
    raw = f"v1:{seq}".encode("ascii")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_post_cursor(value: str) -> int:
    """Decode and validate an opaque post cursor, failing closed with a fixed 422."""
    if isinstance(value, str) and _CURSOR_TOKEN_RE.fullmatch(value):
        try:
            padded = value + "=" * (-len(value) % 4)
            raw = base64.urlsafe_b64decode(padded).decode("ascii")
        except ValueError, UnicodeDecodeError, binascii.Error:
            raw = ""
        if match := _CURSOR_RAW_RE.fullmatch(raw):
            seq = int(match.group(1))
            if 1 <= seq <= MAX_INTEGER and encode_post_cursor(seq) == value:
                return seq
    raise TimelineError(
        422,
        "invalid_cursor",
        "before must be a valid next_cursor from a previous posts page.",
    )


def artifact_raw_url(artifact_id: str) -> str:
    if not isinstance(artifact_id, str) or not HEX32_RE.fullmatch(artifact_id):
        raise ValueError("artifact id must be 32 lowercase hexadecimal characters")
    return f"/artifacts/api/files/{artifact_id}/raw"


def _normalize_single_line(value: str, *, min_len: int, max_len: int) -> str:
    if len(value) > MAX_RAW_TEXT_LEN:
        raise ValueError(f"must be at most {max_len} characters after trimming")
    if any(unicodedata.category(ch) in _DISALLOWED_UNICODE for ch in value):
        raise ValueError("must not contain control, format, or surrogate characters")
    cleaned = value.strip()
    if not min_len <= len(cleaned) <= max_len:
        raise ValueError(f"must be {min_len} to {max_len} characters after trimming")
    return cleaned


def _normalize_multiline(value: str, *, min_len: int, max_len: int) -> str:
    if len(value) > MAX_RAW_TEXT_LEN:
        raise ValueError(f"must be at most {max_len} characters after trimming")
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    if any(
        ch not in ("\n", "\t") and unicodedata.category(ch) in _DISALLOWED_UNICODE
        for ch in normalized
    ):
        raise ValueError("must not contain control, format, or surrogate characters")
    cleaned = normalized.strip()
    if min_len > 0 and not min_len <= len(cleaned) <= max_len:
        raise ValueError(f"must be {min_len} to {max_len} characters after trimming")
    if min_len == 0 and len(cleaned) > max_len:
        raise ValueError(f"must be at most {max_len} characters after trimming")
    return cleaned


def _validate_link_url(value: str) -> str:
    if (
        not 1 <= len(value) <= MAX_URL_LEN
        or "\\" in value
        or any(
            ch.isspace() or unicodedata.category(ch) in _DISALLOWED_UNICODE
            for ch in value
        )
    ):
        raise ValueError(
            "must be a valid absolute http(s) URL without whitespace or control characters"
        )
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as exc:
        raise ValueError("must be a valid absolute http(s) URL") from exc
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or "@" in parts.netloc
        or parts.username is not None
        or parts.password is not None
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise ValueError("must be an absolute http(s) URL without credentials")
    return value


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


HandleStr = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]{1,30}$")]
Hex32Str = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
UtcStampStr = Annotated[
    str,
    StringConstraints(
        pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z$"
    ),
]
ArtifactRawUrlStr = Annotated[
    str, StringConstraints(pattern=r"^/artifacts/api/files/[0-9a-f]{32}/raw$")
]
LinkUrlStr = Annotated[str, AfterValidator(_validate_link_url)]
DisplayNameStr = Annotated[
    str,
    AfterValidator(
        lambda value: _normalize_single_line(
            value, min_len=1, max_len=MAX_DISPLAY_NAME_LEN
        )
    ),
]
BioStr = Annotated[
    str,
    AfterValidator(
        lambda value: _normalize_multiline(value, min_len=0, max_len=MAX_BIO_LEN)
    ),
]
BodyStr = Annotated[
    str,
    AfterValidator(
        lambda value: _normalize_multiline(value, min_len=1, max_len=MAX_BODY_LEN)
    ),
]
VersionInt = Annotated[int, Field(ge=1, le=MAX_INTEGER)]


class ProfileUpsertRequest(StrictModel):
    display_name: DisplayNameStr
    bio: BioStr = ""
    avatar_artifact_id: Hex32Str | None = None
    expected_version: VersionInt | None = None


class PostCreateRequest(StrictModel):
    profile: HandleStr
    body: BodyStr
    links: Annotated[list[LinkUrlStr], Field(max_length=MAX_LINKS)] = Field(
        default_factory=list
    )
    reply_to: Hex32Str | None = None

    @model_validator(mode="after")
    def check_unique_links(self) -> PostCreateRequest:
        if len(set(self.links)) != len(self.links):
            raise ValueError("links must be unique")
        return self


class ProfileSummary(StrictModel):
    handle: HandleStr
    display_name: Annotated[str, Field(min_length=1, max_length=MAX_DISPLAY_NAME_LEN)]
    avatar_artifact_id: Hex32Str | None
    avatar_url: ArtifactRawUrlStr | None

    @model_validator(mode="after")
    def check_avatar_url(self) -> ProfileSummary:
        expected = (
            artifact_raw_url(self.avatar_artifact_id)
            if self.avatar_artifact_id is not None
            else None
        )
        if self.avatar_url != expected:
            raise ValueError("avatar_url must match avatar_artifact_id")
        return self


class ProfileResponse(StrictModel):
    handle: HandleStr
    display_name: Annotated[str, Field(min_length=1, max_length=MAX_DISPLAY_NAME_LEN)]
    bio: Annotated[str, Field(max_length=MAX_BIO_LEN)]
    avatar_artifact_id: Hex32Str | None
    avatar_url: ArtifactRawUrlStr | None
    version: Annotated[int, Field(ge=1, le=MAX_INTEGER)]
    created_at: UtcStampStr
    updated_at: UtcStampStr

    @model_validator(mode="after")
    def check_avatar_url(self) -> ProfileResponse:
        expected = (
            artifact_raw_url(self.avatar_artifact_id)
            if self.avatar_artifact_id is not None
            else None
        )
        if self.avatar_url != expected:
            raise ValueError("avatar_url must match avatar_artifact_id")
        return self


class ProfileListResponse(StrictModel):
    profiles: Annotated[list[ProfileResponse], Field(max_length=MAX_PROFILES)]


class PostMediaResponse(StrictModel):
    artifact_id: Hex32Str
    alt: Annotated[str, Field(min_length=1, max_length=MAX_ALT_LEN)]
    raw_url: ArtifactRawUrlStr

    @model_validator(mode="after")
    def check_raw_url(self) -> PostMediaResponse:
        if self.raw_url != artifact_raw_url(self.artifact_id):
            raise ValueError("raw_url must match artifact_id")
        return self


class ReplySummaryResponse(StrictModel):
    id: Hex32Str
    profile: ProfileSummary
    body: Annotated[str, Field(min_length=1, max_length=MAX_BODY_LEN)]
    created_at: UtcStampStr


class PostResponse(StrictModel):
    id: Hex32Str
    profile: ProfileSummary
    body: Annotated[str, Field(min_length=1, max_length=MAX_BODY_LEN)]
    links: Annotated[list[LinkUrlStr], Field(max_length=MAX_LINKS)]
    media: Annotated[list[PostMediaResponse], Field(max_length=MAX_MEDIA)]
    reply_to: ReplySummaryResponse | None
    created_at: UtcStampStr


class PostPageResponse(StrictModel):
    posts: Annotated[list[PostResponse], Field(max_length=MAX_POST_LIMIT)]
    next_cursor: str | None


class PostDetailResponse(StrictModel):
    post: PostResponse
    parent: PostResponse | None
    replies: Annotated[list[PostResponse], Field(max_length=MAX_REPLIES)]
    reply_count: Annotated[int, Field(ge=0, le=MAX_INTEGER)]


class HealthResponse(StrictModel):
    status: Literal["ok"]
