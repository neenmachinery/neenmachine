"""Raw HTTP intake validation, magic-byte inspection, and bounded async streaming (NM-268 S2d).

All validation rejects malformed or unsupported external input with fixed,
content-free `InvalidIntakeError` codes (`__cause__` and `__context__` cleared)
and never creates temporary or plaintext files on disk.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import unquote_plus

from fastapi import Request
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect

from .errors import InvalidIntakeError
from .store import ALLOWED_MIMES, ALLOWED_SOURCE_KINDS, MAX_DOCUMENT_BYTES, SourceKind

MAX_INTAKE_BYTES = MAX_DOCUMENT_BYTES  # 25 MiB
MAX_QUERY_BYTES = 2048
MAX_EXTERNAL_ID_CHARS = 256
MAX_CONTENT_TYPE_CHARS = 256
MAX_FTYP_BOX_BYTES = 512

_ALLOWED_QUERY_KEYS = frozenset({"source", "external_id"})
_EXTERNAL_ID_RE = re.compile(rf"^[A-Za-z0-9._:/+=-]{{1,{MAX_EXTERNAL_ID_CHARS}}}$")
_BAD_PERCENT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_CONTENT_LENGTH_RE = re.compile(r"^[0-9]{1,20}$")
_TOKEN_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_PARAM_VALUE_RE = re.compile(
    r'^(?:[!#$%&\'*+\-.^_`|~0-9A-Za-z]+|"(?:[\t \x21\x23-\x5b\x5d-\x7e]|\\[\t \x21-\x7e])*")$'
)
_PDF_MAGIC_RE = re.compile(rb"^%PDF-[12]\.[0-9]")

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_WEBP_SUBCHUNKS = frozenset({b"VP8 ", b"VP8L", b"VP8X"})
_JPEG_START_MARKERS = frozenset(
    {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC4,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCC,
        0xCD,
        0xCE,
        0xCF,
        0xDB,
        0xDD,
        0xFE,
        *range(0xE0, 0xF0),
    }
)
_HEIC_BRANDS = frozenset(
    {
        b"heic",
        b"heix",
        b"heim",
        b"heis",
        b"hevc",
        b"hevx",
        b"hevm",
        b"hevs",
    }
)
_HEIF_STRUCTURAL_BRANDS = frozenset({b"mif1", b"msf1"})
_NON_HEIF_BRANDS = frozenset(
    {
        b"avif",
        b"avis",
        b"mp41",
        b"mp42",
        b"M4V ",
        b"M4A ",
        b"qt  ",
    }
)


@dataclass(frozen=True, slots=True)
class IntakeParams:
    """Validated HTTP intake request parameters (redacts `external_id` in repr/str)."""

    source: SourceKind
    external_id: str | None
    mime: str
    content_length: int | None

    def __repr__(self) -> str:
        return (
            f"IntakeParams(source={self.source!r}, "
            f"has_external_id={self.external_id is not None}, "
            f"mime={self.mime!r}, content_length={self.content_length!r})"
        )

    __str__ = __repr__


def _strict_unquote(raw: str, error_code: str) -> str:
    if _BAD_PERCENT_RE.search(raw) is not None:
        raise InvalidIntakeError(error_code)
    failed = False
    decoded = ""
    try:
        decoded = unquote_plus(raw, encoding="utf-8", errors="strict")
    except UnicodeDecodeError:
        failed = True
    if failed:
        raise InvalidIntakeError(error_code)
    return decoded


def _decode_raw_query(raw_query: bytes) -> str:
    if type(raw_query) is not bytes or len(raw_query) > MAX_QUERY_BYTES:
        raise InvalidIntakeError("invalid_query")
    failed = False
    text = ""
    try:
        text = raw_query.decode("ascii", errors="strict")
    except UnicodeDecodeError:
        failed = True
    if failed:
        raise InvalidIntakeError("invalid_query")
    return text


def _parse_query_pairs(query_text: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for segment in query_text.split("&"):
        if not segment or "=" not in segment:
            raise InvalidIntakeError("invalid_query")
        raw_key, _, raw_val = segment.partition("=")
        key = _strict_unquote(raw_key, "invalid_query")
        if key not in _ALLOWED_QUERY_KEYS:
            raise InvalidIntakeError("invalid_query")
        val_error = "invalid_source_kind" if key == "source" else "invalid_source_ref"
        if key in parsed:
            raise InvalidIntakeError(val_error)
        parsed[key] = _strict_unquote(raw_val, val_error)
    return parsed


def parse_intake_query(raw_query: bytes) -> tuple[SourceKind, str | None]:
    """Strictly parse and bound `source` and optional `external_id` query parameters."""
    query_text = _decode_raw_query(raw_query)
    if not query_text:
        raise InvalidIntakeError("invalid_source_kind")
    parsed = _parse_query_pairs(query_text)

    source = parsed.get("source")
    if source is None or source not in ALLOWED_SOURCE_KINDS:
        raise InvalidIntakeError("invalid_source_kind")

    external_id = parsed.get("external_id")
    if external_id is not None and _EXTERNAL_ID_RE.fullmatch(external_id) is None:
        raise InvalidIntakeError("invalid_source_ref")
    return source, external_id  # type: ignore[return-value]


def _validate_content_type_params(parts: list[str]) -> None:
    seen: set[str] = set()
    for part in parts:
        stripped = part.strip(" \t")
        if not stripped or "=" not in stripped:
            raise InvalidIntakeError("unsupported_mime")
        raw_name, _, raw_value = stripped.partition("=")
        name = raw_name.strip(" \t").lower()
        value = raw_value.strip(" \t")
        if (
            not _TOKEN_RE.fullmatch(name)
            or name == "boundary"
            or name in seen
            or not _PARAM_VALUE_RE.fullmatch(value)
        ):
            raise InvalidIntakeError("unsupported_mime")
        seen.add(name)


def parse_content_type(headers: Headers) -> str:
    """Strictly parse a single allowlisted `Content-Type` media type header."""
    values = headers.getlist("content-type")
    if len(values) != 1:
        raise InvalidIntakeError("unsupported_mime")
    raw = values[0]
    if len(raw) > MAX_CONTENT_TYPE_CHARS or any(
        ch != "\t" and (ord(ch) < 32 or ord(ch) > 126) for ch in raw
    ):
        raise InvalidIntakeError("unsupported_mime")
    parts = raw.split(";")
    media_type = parts[0].strip(" \t").lower()
    if media_type not in ALLOWED_MIMES:
        raise InvalidIntakeError("unsupported_mime")
    if len(parts) > 1:
        _validate_content_type_params(parts[1:])
    return media_type


def validate_content_encoding(headers: Headers) -> None:
    """Reject compressed or unknown `Content-Encoding` / `Transfer-Encoding` headers."""
    enc_values = headers.getlist("content-encoding")
    if enc_values and (
        len(enc_values) != 1 or enc_values[0].strip(" \t").lower() != "identity"
    ):
        raise InvalidIntakeError("unsupported_content_encoding")
    te_values = headers.getlist("transfer-encoding")
    if te_values and (
        len(te_values) != 1 or te_values[0].strip(" \t").lower() != "chunked"
    ):
        raise InvalidIntakeError("unsupported_content_encoding")


def _validate_max_bytes(max_bytes: int) -> int:
    if type(max_bytes) is not int or not (1 <= max_bytes <= MAX_INTAKE_BYTES):
        raise ValueError(f"max_bytes must be an int in 1..{MAX_INTAKE_BYTES}")
    return max_bytes


def parse_content_length(
    headers: Headers,
    *,
    max_bytes: int = MAX_INTAKE_BYTES,
) -> int | None:
    """Validate optional `Content-Length` strictly against smuggling, zero, and 25 MiB cap."""
    cap = _validate_max_bytes(max_bytes)
    values = headers.getlist("content-length")
    if not values:
        return None
    if headers.getlist("transfer-encoding") or len(values) != 1:
        raise InvalidIntakeError("invalid_content_length")
    raw = values[0].strip(" \t")
    if _CONTENT_LENGTH_RE.fullmatch(raw) is None:
        raise InvalidIntakeError("invalid_content_length")
    length = int(raw)
    if length == 0:
        raise InvalidIntakeError("empty_document")
    if length > cap:
        raise InvalidIntakeError("file_too_large")
    return length


def parse_intake_request(request: Request) -> IntakeParams:
    """Validate all query parameters and request headers before reading any body byte."""
    raw_query = request.scope.get("query_string", b"")
    source, external_id = parse_intake_query(raw_query)
    mime = parse_content_type(request.headers)
    validate_content_encoding(request.headers)
    content_length = parse_content_length(request.headers)
    return IntakeParams(
        source=source,
        external_id=external_id,
        mime=mime,
        content_length=content_length,
    )


def _is_pdf_magic(head: bytes) -> bool:
    if len(head) < 8 or _PDF_MAGIC_RE.match(head) is None:
        return False
    return len(head) == 8 or head[8:9] in (b"\r", b"\n", b" ", b"\t")


def _is_jpeg_magic(head: bytes) -> bool:
    return (
        len(head) >= 4
        and head[:3] == b"\xff\xd8\xff"
        and head[3] in _JPEG_START_MARKERS
    )


def _is_png_magic(head: bytes) -> bool:
    return len(head) >= len(_PNG_MAGIC) and head[: len(_PNG_MAGIC)] == _PNG_MAGIC


def _is_webp_magic(head: bytes) -> bool:
    return (
        len(head) >= 16
        and head[:4] == b"RIFF"
        and int.from_bytes(head[4:8], "little") >= 4
        and head[8:12] == b"WEBP"
        and head[12:16] in _WEBP_SUBCHUNKS
    )


def _parse_ftyp_brands(
    head: bytes, total_len: int
) -> tuple[bytes, frozenset[bytes]] | None:
    if len(head) < 16 or head[4:8] != b"ftyp":
        return None
    box_size = int.from_bytes(head[:4], "big")
    if (
        box_size < 16
        or box_size > total_len
        or box_size > MAX_FTYP_BOX_BYTES
        or (box_size - 16) % 4 != 0
    ):
        return None
    major = head[8:12]
    compat = frozenset(head[offset : offset + 4] for offset in range(16, box_size, 4))
    return major, compat


def _is_heic_or_heif_magic(head: bytes, total_len: int, *, require_heic: bool) -> bool:
    parsed = _parse_ftyp_brands(head, total_len)
    if parsed is None:
        return False
    major, compat = parsed
    if compat & _NON_HEIF_BRANDS:
        return False
    if major in _HEIC_BRANDS:
        return True
    if major not in _HEIF_STRUCTURAL_BRANDS:
        return False
    return bool(compat & _HEIC_BRANDS) if require_heic else True


_MAGIC_VALIDATORS: dict[str, Callable[[bytes, int], bool]] = {
    "application/pdf": lambda head, _n: _is_pdf_magic(head),
    "image/jpeg": lambda head, _n: _is_jpeg_magic(head),
    "image/png": lambda head, _n: _is_png_magic(head),
    "image/webp": lambda head, _n: _is_webp_magic(head),
    "image/heic": lambda head, n: _is_heic_or_heif_magic(head, n, require_heic=True),
    "image/heif": lambda head, n: _is_heic_or_heif_magic(head, n, require_heic=False),
}


def validate_magic_bytes(
    data: bytes | bytearray | memoryview,
    declared_mime: str,
) -> None:
    """Confirm body header magic bytes match the declared allowlisted MIME type."""
    validator = _MAGIC_VALIDATORS.get(declared_mime)
    if validator is None:
        raise InvalidIntakeError("unsupported_mime")
    view = memoryview(data).cast("B")
    total_len = len(view)
    if total_len == 0:
        raise InvalidIntakeError("empty_document")
    head = bytes(view[:MAX_FTYP_BOX_BYTES])
    if not validator(head, total_len):
        raise InvalidIntakeError("mime_mismatch")


async def read_bounded_body(
    request: Request,
    *,
    max_bytes: int = MAX_INTAKE_BYTES,
    expected_length: int | None = None,
) -> bytes:
    """Asynchronously stream one raw body under a strict byte cap; zero temp files."""
    cap = _validate_max_bytes(max_bytes)
    buf = bytearray()
    disconnected = False
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            next_len = len(buf) + len(chunk)
            if next_len > cap:
                buf.clear()
                raise InvalidIntakeError("file_too_large")
            if expected_length is not None and next_len > expected_length:
                buf.clear()
                raise InvalidIntakeError("invalid_content_length")
            buf.extend(chunk)
    except ClientDisconnect:
        buf.clear()
        disconnected = True
    if disconnected:
        raise InvalidIntakeError("incomplete_body")
    if not buf:
        raise InvalidIntakeError("empty_document")
    if expected_length is not None and len(buf) != expected_length:
        buf.clear()
        raise InvalidIntakeError("incomplete_body")
    payload = bytes(buf)
    buf.clear()
    return payload
