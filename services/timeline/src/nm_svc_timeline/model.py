"""Strict timeline models, validation, cursor encoding, and domain errors."""

import base64
import binascii
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal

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
DEFAULT_EVENT_LIMIT = 100
MAX_EVENT_LIMIT = 200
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
MAX_ACTIVITY_EVENT_TITLE_CHARS = 500
MAX_ACTIVITY_EVENT_TITLE_BYTES = 2000
MAX_ACTIVITY_AUTHOR_NAME_CHARS = 100
MAX_ACTIVITY_AUTHOR_NAME_BYTES = 400
MAX_ACTIVITY_AUTHOR_LOGIN_CHARS = 320
MAX_ACTIVITY_AUTHOR_LOGIN_BYTES = 1280
ACTIVITY_EVENT_KIND_POST_CREATED = "post_created"

HANDLE_RE = re.compile(r"^[a-z0-9_]{1,30}$", re.ASCII)
HEX32_RE = re.compile(r"^[0-9a-f]{32}$", re.ASCII)
UTC_STAMP_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z$",
    re.ASCII,
)
_CURSOR_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$", re.ASCII)
_CURSOR_RAW_RE = re.compile(r"^v1:([1-9][0-9]{0,18})$", re.ASCII)
_EVENT_CURSOR_RE = re.compile(r"^(?:0|[1-9][0-9]{0,18})$", re.ASCII)
_EVENT_LIMIT_RE = re.compile(r"^[1-9][0-9]{0,2}$", re.ASCII)
_DISALLOWED_UNICODE = frozenset(("Cc", "Cf", "Cs", "Zl", "Zp"))
_DISALLOWED_URL_UNICODE = _DISALLOWED_UNICODE | frozenset(("Zs",))
_HTTP_URL_PREFIX_RE = re.compile(r"^[Hh][Tt][Tt][Pp][Ss]?://([^/?#]+)", re.ASCII)
_PORT_RE = re.compile(r"^[1-9][0-9]{0,4}$", re.ASCII)
_IPV4_OCTET_RE = re.compile(r"^(?:0|[1-9][0-9]{0,2})$", re.ASCII)
_IPV6_HEX_RE = re.compile(r"^[0-9A-Fa-f]{1,4}$", re.ASCII)
_HOST_LABEL_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$", re.ASCII
)
_NUMERIC_LABEL_RE = re.compile(r"^(?:[0-9]+|0[xX][0-9A-Fa-f]*)$", re.ASCII)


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


def parse_event_cursor(value: str) -> int:
    """Validate a canonical non-negative decimal SQLite int64 cursor for /events."""
    if isinstance(value, str) and _EVENT_CURSOR_RE.fullmatch(value):
        parsed = int(value)
        if 0 <= parsed <= MAX_INTEGER:
            return parsed
    raise TimelineError(
        422,
        "invalid_cursor",
        f"after must be a canonical decimal integer from 0 to {MAX_INTEGER}.",
    )


def parse_event_limit(value: str) -> int:
    """Validate a canonical decimal page size (1..200) for /events."""
    if isinstance(value, str) and _EVENT_LIMIT_RE.fullmatch(value):
        parsed = int(value)
        if 1 <= parsed <= MAX_EVENT_LIMIT:
            return parsed
    raise TimelineError(
        422,
        "invalid_request",
        f"limit must be a canonical decimal integer from 1 to {MAX_EVENT_LIMIT}.",
    )


def _validate_author_part(
    value: object,
    *,
    label: str,
    max_chars: int,
    max_bytes: int,
    internal: bool,
) -> str:
    detail = (
        f"author {label} must be 1 to {max_chars} printable characters "
        f"and at most {max_bytes} UTF-8 bytes."
    )
    if (
        not isinstance(value, str)
        or not value.isprintable()
        or any(unicodedata.category(ch) in _DISALLOWED_UNICODE for ch in value)
    ):
        if internal:
            raise ValueError(detail)
        raise TimelineError(422, "invalid_request", detail)
    cleaned = value.strip()
    if not 1 <= len(cleaned) <= max_chars:
        if internal:
            raise ValueError(detail)
        raise TimelineError(422, "invalid_request", detail)
    try:
        encoded = cleaned.encode("utf-8")
    except UnicodeEncodeError:
        if internal:
            raise ValueError(detail) from None
        raise TimelineError(422, "invalid_request", detail) from None
    if len(encoded) > max_bytes:
        if internal:
            raise ValueError(detail)
        raise TimelineError(422, "invalid_request", detail)
    return cleaned


def validate_activity_author(
    author: object, *, internal: bool = False
) -> tuple[str, str | None]:
    """Validate producer activity author fields against shared neenmachine feed bounds."""
    if not isinstance(author, Author):
        detail = "activity event requires a valid author."
        if internal:
            raise ValueError(detail)
        raise TimelineError(422, "invalid_request", detail)
    name = _validate_author_part(
        author.name,
        label="name",
        max_chars=MAX_ACTIVITY_AUTHOR_NAME_CHARS,
        max_bytes=MAX_ACTIVITY_AUTHOR_NAME_BYTES,
        internal=internal,
    )
    login = (
        None
        if author.login is None
        else _validate_author_part(
            author.login,
            label="login",
            max_chars=MAX_ACTIVITY_AUTHOR_LOGIN_CHARS,
            max_bytes=MAX_ACTIVITY_AUTHOR_LOGIN_BYTES,
            internal=internal,
        )
    )
    return name, login


def validate_occurred_at(value: object, *, internal: bool = False) -> str:
    """Validate a canonical 27-character UTC timestamp with microsecond precision."""
    detail = "occurred_at must be a canonical UTC timestamp."
    if (
        not isinstance(value, str)
        or len(value) != 27
        or not UTC_STAMP_RE.fullmatch(value)
    ):
        if internal:
            raise ValueError(detail)
        raise TimelineError(422, "invalid_request", detail)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        if internal:
            raise ValueError(detail) from None
        raise TimelineError(422, "invalid_request", detail) from None
    if parsed.isoformat(timespec="microseconds").replace("+00:00", "Z") != value:
        if internal:
            raise ValueError(detail)
        raise TimelineError(422, "invalid_request", detail)
    return value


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


def _is_valid_port(value: str) -> bool:
    return bool(_PORT_RE.fullmatch(value)) and int(value) <= 65535


def _is_valid_ipv4(value: str) -> bool:
    parts = value.split(".")
    return len(parts) == 4 and all(
        _IPV4_OCTET_RE.fullmatch(part) and int(part) <= 255 for part in parts
    )


def _is_valid_ipv6(value: str) -> bool:
    if not value:
        return False
    halves = value.split("::")
    if len(halves) > 2:
        return False
    compressed = len(halves) == 2
    left = halves[0].split(":") if halves[0] else []
    right = halves[1].split(":") if compressed and halves[1] else []
    tail = right if compressed else left
    groups = 0
    if tail and "." in tail[-1]:
        if not _is_valid_ipv4(tail[-1]):
            return False
        tail = tail[:-1]
        groups += 2
    hex_groups = left + tail if compressed else tail
    if not all(_IPV6_HEX_RE.fullmatch(part) for part in hex_groups):
        return False
    groups += len(hex_groups)
    return groups < 8 if compressed else groups == 8


def _is_valid_hostname(value: str) -> bool:
    host = value.removesuffix(".")
    if not 1 <= len(host) <= 253:
        return False
    labels = host.split(".")
    if not all(_HOST_LABEL_RE.fullmatch(label) for label in labels):
        return False
    return not _NUMERIC_LABEL_RE.fullmatch(labels[-1])


def is_safe_http_url(value: object) -> bool:
    """Validate an absolute http(s) URL using the shared lexical wire contract.

    Mirrored identically in web/src/pages/timelineApi.ts (isSafeHttpUrl) so server
    and web cannot drift across language-native URL parsers.
    """
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_URL_LEN:
        return False
    if "\\" in value or any(
        unicodedata.category(ch) in _DISALLOWED_URL_UNICODE for ch in value
    ):
        return False
    match = _HTTP_URL_PREFIX_RE.match(value)
    if match is None:
        return False
    authority = match.group(1)
    if "@" in authority:
        return False
    if authority.startswith("["):
        close = authority.find("]")
        if close == -1:
            return False
        host = authority[1:close]
        suffix = authority[close + 1 :]
        if suffix and (not suffix.startswith(":") or not _is_valid_port(suffix[1:])):
            return False
        return _is_valid_ipv6(host)
    if "[" in authority or "]" in authority:
        return False
    parts = authority.split(":")
    if len(parts) > 2:
        return False
    host = parts[0]
    if len(parts) == 2 and not _is_valid_port(parts[1]):
        return False
    return _is_valid_ipv4(host) or _is_valid_hostname(host)


def _validate_link_url(value: str) -> str:
    if not is_safe_http_url(value):
        raise ValueError(
            "must be a valid absolute http(s) URL without credentials, whitespace, or control characters"
        )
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
AltStr = Annotated[
    str,
    AfterValidator(
        lambda value: _normalize_multiline(value, min_len=1, max_len=MAX_ALT_LEN)
    ),
]
VersionInt = Annotated[int, Field(ge=1, le=MAX_INTEGER)]


class ProfileUpsertRequest(StrictModel):
    display_name: DisplayNameStr
    bio: BioStr = ""
    avatar_artifact_id: Hex32Str | None = None
    expected_version: VersionInt | None = None


class PostMediaInput(StrictModel):
    artifact_id: Hex32Str
    alt: AltStr


class PostCreateRequest(StrictModel):
    profile: HandleStr
    body: BodyStr
    links: Annotated[list[LinkUrlStr], Field(max_length=MAX_LINKS)] = Field(
        default_factory=list
    )
    media: Annotated[list[PostMediaInput], Field(max_length=MAX_MEDIA)] = Field(
        default_factory=list
    )
    reply_to: Hex32Str | None = None
    idempotency_key: Hex32Str | None = None

    @model_validator(mode="after")
    def check_unique_items(self) -> PostCreateRequest:
        if len(set(self.links)) != len(self.links):
            raise ValueError("links must be unique")
        if len({item.artifact_id for item in self.media}) != len(self.media):
            raise ValueError("media artifact_id values must be unique")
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


class ActivityEventAuthorResponse(StrictModel):
    name: Annotated[str, Field(min_length=1, max_length=MAX_ACTIVITY_AUTHOR_NAME_CHARS)]
    login: (
        Annotated[str, Field(min_length=1, max_length=MAX_ACTIVITY_AUTHOR_LOGIN_CHARS)]
        | None
    )


class PostCreatedMetadataResponse(StrictModel):
    profile_handle: HandleStr
    post_id: Hex32Str


class ActivityEventResponse(StrictModel):
    id: Annotated[int, Field(ge=1, le=MAX_INTEGER)]
    kind: Literal["post_created"]
    object_id: Hex32Str
    event_title: Annotated[
        str, Field(min_length=1, max_length=MAX_ACTIVITY_EVENT_TITLE_CHARS)
    ]
    author: ActivityEventAuthorResponse
    occurred_at: UtcStampStr
    metadata: PostCreatedMetadataResponse

    @model_validator(mode="after")
    def check_canonical_post_created(self) -> ActivityEventResponse:
        if self.metadata.post_id != self.object_id:
            raise ValueError("metadata.post_id must match object_id")
        expected_title = f"@{self.metadata.profile_handle} posted an update"
        if self.event_title != expected_title:
            raise ValueError("event_title must match canonical post_created format")
        return self


class ActivityEventPageResponse(StrictModel):
    events: Annotated[list[ActivityEventResponse], Field(max_length=MAX_EVENT_LIMIT)]
    next_after: Annotated[int, Field(ge=0, le=MAX_INTEGER)]
    has_more: bool


class HealthResponse(StrictModel):
    status: Literal["ok"]
