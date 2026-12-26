"""Complete HTTP API models, strict request parsing, serializers, and routes (NM-268 R2).

Keeps `app.py` focused on service composition and lifespan while enforcing
strict query/header/body allowlists, fixed content-free error codes, compare-and-set
versioning (`expected_version` / `ETag` / `If-Match`), `Cache-Control: no-store`,
authenticated bounded-memory raw streaming, and post-commit runner wakeups.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any
from urllib.parse import unquote_plus

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect
from starlette.types import Send

from .errors import (
    DOCUMENT_STATE_ERROR_CODES,
    DOMAIN_VALIDATION_ERROR_CODES,
    DomainValidationError,
    VaultCorruptionError,
    VaultError,
    VaultNotReadyError,
)
from .intake import MAX_CONTENT_TYPE_CHARS, MAX_QUERY_BYTES
from .models import (
    ALLOWED_QUERY_FIELDS,
    DEFAULT_TEXT_LIMIT,
    DocumentCorrection,
    DocumentDetail,
    DocumentListPage,
    DocumentQuery,
    DocumentTextRange,
    validate_text_range_params,
)
from .runner import ProcessingRunner
from .store import (
    ALLOWED_MIMES,
    MAX_DOCUMENT_BYTES,
    DocumentStore,
    DocumentSummary,
    ReprocessReceipt,
)
from .tax import (
    DEFAULT_TAX_SUMMARY_LIMIT,
    TAX_INDEX_ENTRY_NAME,
    StreamingZipWriter,
    TaxBucket,
    TaxExportBlockedError,
    TaxExportEntry,
    TaxExportPlan,
    TaxYearSummary,
    build_tax_year_summary,
    iter_tax_index_csv_chunks,
    plan_tax_export,
    safe_tax_download_filename,
    validate_tax_bucket,
    validate_tax_summary_limit,
    validate_tax_summary_offset,
    validate_tax_year,
)

MAX_JSON_BODY_BYTES = 64 * 1024  # 64 KiB cap for JSON metadata/control payloads
MAX_VERSION = 2**63 - 1
RAW_STREAM_CHUNK_BYTES = 64 * 1024  # 64 KiB streaming chunks over bounded memory

NO_STORE_HEADERS: dict[str, str] = {"Cache-Control": "no-store"}

SAFE_MIME_EXTENSIONS: dict[str, str] = {
    "application/pdf": "pdf",
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/heic": "heic",
    "image/heif": "heif",
}
assert frozenset(SAFE_MIME_EXTENSIONS) == ALLOWED_MIMES

API_REQUEST_ERROR_RESPONSES: dict[str, tuple[int, str]] = {
    "invalid_range": (416, "Invalid or unsatisfiable byte range."),
    "invalid_query": (422, "Invalid query parameters."),
    "invalid_json": (422, "Request body must be a valid JSON object."),
    "invalid_version": (422, "A valid expected version is required."),
    "unsupported_media_type": (415, "JSON content type is required."),
    "unsupported_content_encoding": (415, "Unsupported content encoding."),
    "request_too_large": (413, "Request body exceeds the size limit."),
    "invalid_content_length": (400, "Invalid Content-Length header."),
    "incomplete_body": (400, "Incomplete request body."),
    "review_gaps_unacknowledged": (
        409,
        "Review gaps must be acknowledged before exporting.",
    ),
    "tax_export_limit_exceeded": (
        409,
        "Tax export exceeds archive safety limits.",
    ),
}

DOMAIN_VALIDATION_RESPONSES: dict[str, tuple[int, str]] = {
    "unknown_field": (422, "Request contains an unsupported field."),
    "empty_correction": (422, "At least one editable field is required."),
    "invalid_display_name": (422, "Invalid display name."),
    "invalid_category": (422, "Invalid document category."),
    "invalid_tags": (422, "Invalid tags."),
    "invalid_date": (422, "Invalid ISO date."),
    "expiry_before_issue": (422, "Expiry date cannot precede issue date."),
    "category_expiry_mismatch": (422, "Expiry date is not allowed for this category."),
    "category_tax_year_mismatch": (422, "Tax year is only allowed for tax receipts."),
    "invalid_tax_year": (422, "Invalid tax year."),
    "invalid_confirmations": (422, "Invalid field confirmations."),
    "invalid_reminders_enabled": (422, "Invalid reminders_enabled value."),
    "invalid_search_query": (422, "Invalid search query."),
    "invalid_filter": (422, "Invalid filter parameter."),
    "invalid_pagination": (422, "Invalid pagination parameter."),
    "invalid_text_range": (422, "Invalid text range parameter."),
    "invalid_purge_confirmation": (422, "Invalid permanent delete confirmation."),
    "invalid_retention": (422, "Invalid retention parameter."),
}
assert frozenset(DOMAIN_VALIDATION_RESPONSES) == DOMAIN_VALIDATION_ERROR_CODES

DOCUMENT_STATE_RESPONSES: dict[str, tuple[int, str]] = {
    "document_trashed": (409, "Document is in trash."),
    "document_not_trashed": (409, "Document is not in trash."),
    "document_already_trashed": (409, "Document is already in trash."),
    "document_processing": (409, "Document is already processing."),
}
assert frozenset(DOCUMENT_STATE_RESPONSES) == DOCUMENT_STATE_ERROR_CODES

_DOC_ID_RE = re.compile(r"^doc_[0-9a-f]{32}$")
_BAD_PERCENT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_CONTENT_LENGTH_RE = re.compile(r"^[0-9]{1,20}$")
_TOKEN_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_PARAM_VALUE_RE = re.compile(
    r'^(?:[!#$%&\'*+\-.^_`|~0-9A-Za-z]+|"(?:[\t \x21\x23-\x5b\x5d-\x7e]|\\[\t \x21-\x7e])*")$'
)
_ETAG_RE = re.compile(r'^"v([1-9][0-9]{0,18})"$')
_VERSION_STR_RE = re.compile(r"^[1-9][0-9]{0,18}$")
_RANGE_RE = re.compile(r"bytes=([0-9]{0,19})-([0-9]{0,19})", re.IGNORECASE)
_FOUR_DIGIT_RE = re.compile(r"^[0-9]{4}$")
_POS_SMALL_INT_RE = re.compile(r"^[1-9][0-9]{0,5}$")
_POS_MED_INT_RE = re.compile(r"^[1-9][0-9]{0,8}$")
_NONNEG_INT_RE = re.compile(r"^(?:0|[1-9][0-9]{0,8})$")

_LIST_BOOL_FIELDS = frozenset({"needs_review", "reminders_enabled", "trash"})
_TEXT_QUERY_KEYS = frozenset({"page", "offset", "limit"})
_DELETE_QUERY_KEYS = frozenset({"expected_version"})
_VERSION_ONLY_KEYS = frozenset({"expected_version"})
_PURGE_BODY_KEYS = frozenset({"expected_version", "confirmation"})
_TAX_SUMMARY_QUERY_KEYS = frozenset({"limit", "bucket", "offset"})
_TAX_EXPORT_QUERY_KEYS = frozenset({"acknowledge_review_gaps"})


class _ClosingStreamingResponse(StreamingResponse):
    """StreamingResponse that deterministically closes its async iterator on exit."""

    async def stream_response(self, send: Send) -> None:
        iterator = self.body_iterator
        try:
            await super().stream_response(send)
        finally:
            aclose = getattr(iterator, "aclose", None)
            if callable(aclose):
                await aclose()


class ApiRequestError(VaultError):
    """Fixed, content-free HTTP framing, query, header, or JSON parsing error."""

    def __init__(self, code: str) -> None:
        if type(code) is not str or code not in API_REQUEST_ERROR_RESPONSES:
            raise ValueError("unsupported api request error code")
        super().__init__(code)


class _DuplicateJsonKeyError(ValueError):
    """Internal sentinel for rejecting duplicate keys during JSON decoding."""


def format_etag(version: int) -> str:
    """Return a strong, content-free ETag representing a document CAS version."""
    return f'"v{version}"'


def serialize_summary(summary: DocumentSummary) -> dict[str, Any]:
    """Serialize operational `DocumentSummary` fields without any private content."""
    return {
        "id": summary.id,
        "state": summary.state,
        "review_state": summary.review_state,
        "version": summary.version,
        "source_kind": summary.source_kind,
        "mime": summary.mime,
        "ciphertext_size": summary.ciphertext_size,
        "created_at": summary.created_at,
        "updated_at": summary.updated_at,
        "deleted_at": summary.deleted_at,
        "last_error_code": summary.last_error_code,
    }


def safe_raw_filename(doc_id: str, mime: str) -> str:
    """Build a generic ASCII download filename (`document-<opaque-id>.<safe-ext>`)."""
    ext = SAFE_MIME_EXTENSIONS.get(mime)
    if type(doc_id) is not str or _DOC_ID_RE.fullmatch(doc_id) is None or ext is None:
        raise VaultCorruptionError()
    return f"document-{doc_id}.{ext}"


def raw_response_headers(
    doc_id: str,
    mime: str,
    version: int,
    content_length: int,
) -> dict[str, str]:
    """Build safe, generic, non-cacheable headers for authenticated raw delivery."""
    filename = safe_raw_filename(doc_id, mime)
    return {
        "Cache-Control": "no-store",
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Content-Length": str(content_length),
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox",
        "ETag": format_etag(version),
    }


def _json_response(
    payload: dict[str, Any],
    *,
    status_code: int = 200,
    version: int | None = None,
) -> JSONResponse:
    headers = dict(NO_STORE_HEADERS)
    if version is not None:
        headers["ETag"] = format_etag(version)
    return JSONResponse(payload, status_code=status_code, headers=headers)


def _decode_raw_query(raw_query: bytes) -> str:
    if type(raw_query) is not bytes or len(raw_query) > MAX_QUERY_BYTES:
        raise ApiRequestError("invalid_query")
    failed = False
    text = ""
    try:
        text = raw_query.decode("ascii", errors="strict")
    except UnicodeDecodeError:
        failed = True
    if failed:
        raise ApiRequestError("invalid_query")
    return text


def _strict_unquote(raw: str, error_factory: Callable[[], VaultError]) -> str:
    if _BAD_PERCENT_RE.search(raw) is not None:
        raise error_factory()
    failed = False
    decoded = ""
    try:
        decoded = unquote_plus(raw, encoding="utf-8", errors="strict")
    except UnicodeDecodeError:
        failed = True
    if failed:
        raise error_factory()
    return decoded


def _parse_query_map(
    raw_query: bytes,
    *,
    allowed_keys: frozenset[str],
    value_error_for_key: Callable[[str], VaultError],
) -> dict[str, str]:
    query_text = _decode_raw_query(raw_query)
    if not query_text:
        return {}
    parsed: dict[str, str] = {}
    key_err = lambda: ApiRequestError("invalid_query")
    for segment in query_text.split("&"):
        if not segment or "=" not in segment:
            raise ApiRequestError("invalid_query")
        raw_key, _, raw_val = segment.partition("=")
        key = _strict_unquote(raw_key, key_err)
        if key not in allowed_keys or key in parsed:
            raise ApiRequestError("invalid_query")
        parsed[key] = _strict_unquote(raw_val, lambda k=key: value_error_for_key(k))
    return parsed


def _require_empty_query(raw_query: bytes) -> None:
    if raw_query:
        raise ApiRequestError("invalid_query")


def _parse_strict_bool(raw: str) -> bool:
    if raw == "true":
        return True
    if raw == "false":
        return False
    raise DomainValidationError("invalid_filter")


def _parse_strict_int(
    raw: str,
    *,
    pattern: re.Pattern[str],
    error_factory: Callable[[], VaultError],
) -> int:
    if pattern.fullmatch(raw) is None:
        raise error_factory()
    return int(raw)


def _list_value_error(key: str) -> VaultError:
    if key == "q":
        return DomainValidationError("invalid_search_query")
    if key in {"limit", "cursor"}:
        return DomainValidationError("invalid_pagination")
    return DomainValidationError("invalid_filter")


def parse_list_query(raw_query: bytes) -> DocumentQuery:
    """Strictly parse `GET /documents/api/documents` query params into `DocumentQuery`."""
    parsed = _parse_query_map(
        raw_query,
        allowed_keys=ALLOWED_QUERY_FIELDS,
        value_error_for_key=_list_value_error,
    )
    kwargs: dict[str, Any] = {}
    for key, raw_val in parsed.items():
        if key in _LIST_BOOL_FIELDS:
            kwargs[key] = _parse_strict_bool(raw_val)
        elif key == "tax_year":
            kwargs[key] = _parse_strict_int(
                raw_val,
                pattern=_FOUR_DIGIT_RE,
                error_factory=lambda: DomainValidationError("invalid_filter"),
            )
        elif key == "limit":
            kwargs[key] = _parse_strict_int(
                raw_val,
                pattern=_POS_SMALL_INT_RE,
                error_factory=lambda: DomainValidationError("invalid_pagination"),
            )
        else:
            kwargs[key] = raw_val
    return DocumentQuery(**kwargs)


def parse_text_query(raw_query: bytes) -> tuple[int | None, int, int]:
    """Strictly parse `GET /documents/api/documents/{id}/text` range parameters."""
    text_err = lambda: DomainValidationError("invalid_text_range")
    parsed = _parse_query_map(
        raw_query,
        allowed_keys=_TEXT_QUERY_KEYS,
        value_error_for_key=lambda _k: text_err(),
    )
    page = (
        _parse_strict_int(
            parsed["page"], pattern=_POS_SMALL_INT_RE, error_factory=text_err
        )
        if "page" in parsed
        else None
    )
    offset = (
        _parse_strict_int(
            parsed["offset"], pattern=_NONNEG_INT_RE, error_factory=text_err
        )
        if "offset" in parsed
        else 0
    )
    limit = (
        _parse_strict_int(
            parsed["limit"], pattern=_POS_MED_INT_RE, error_factory=text_err
        )
        if "limit" in parsed
        else DEFAULT_TEXT_LIMIT
    )
    validate_text_range_params(page=page, offset=offset, limit=limit)
    return page, offset, limit


def parse_delete_query_version(raw_query: bytes) -> int | None:
    """Strictly parse optional `?expected_version=<n>` on `DELETE /documents/{id}`."""
    ver_err = lambda: ApiRequestError("invalid_version")
    parsed = _parse_query_map(
        raw_query,
        allowed_keys=_DELETE_QUERY_KEYS,
        value_error_for_key=lambda _k: ver_err(),
    )
    if "expected_version" not in parsed:
        return None
    version = _parse_strict_int(
        parsed["expected_version"], pattern=_VERSION_STR_RE, error_factory=ver_err
    )
    if version > MAX_VERSION:
        raise ApiRequestError("invalid_version")
    return version


def parse_if_match_version(headers: Headers) -> int | None:
    """Parse an optional strong single-value `If-Match: "v<n>"` CAS version header."""
    values = headers.getlist("if-match")
    if not values:
        return None
    if len(values) != 1:
        raise ApiRequestError("invalid_version")
    match = _ETAG_RE.fullmatch(values[0].strip(" \t"))
    if match is None:
        raise ApiRequestError("invalid_version")
    version = int(match.group(1))
    if version > MAX_VERSION:
        raise ApiRequestError("invalid_version")
    return version


def _validate_json_content_type_params(parts: list[str]) -> None:
    seen: set[str] = set()
    for part in parts:
        stripped = part.strip(" \t")
        if not stripped or "=" not in stripped:
            raise ApiRequestError("unsupported_media_type")
        raw_name, _, raw_value = stripped.partition("=")
        name = raw_name.strip(" \t").lower()
        value = raw_value.strip(" \t")
        if (
            not _TOKEN_RE.fullmatch(name)
            or name != "charset"
            or name in seen
            or not _PARAM_VALUE_RE.fullmatch(value)
        ):
            raise ApiRequestError("unsupported_media_type")
        unquoted = value[1:-1] if len(value) >= 2 and value[0] == '"' else value
        if unquoted.lower() != "utf-8":
            raise ApiRequestError("unsupported_media_type")
        seen.add(name)


def _validate_json_content_type(headers: Headers) -> None:
    values = headers.getlist("content-type")
    if len(values) != 1:
        raise ApiRequestError("unsupported_media_type")
    raw = values[0]
    if len(raw) > MAX_CONTENT_TYPE_CHARS or any(
        ch != "\t" and (ord(ch) < 32 or ord(ch) > 126) for ch in raw
    ):
        raise ApiRequestError("unsupported_media_type")
    parts = raw.split(";")
    if parts[0].strip(" \t").lower() != "application/json":
        raise ApiRequestError("unsupported_media_type")
    if len(parts) > 1:
        _validate_json_content_type_params(parts[1:])


def _validate_json_transfer_headers(headers: Headers) -> None:
    enc_values = headers.getlist("content-encoding")
    if enc_values and (
        len(enc_values) != 1 or enc_values[0].strip(" \t").lower() != "identity"
    ):
        raise ApiRequestError("unsupported_content_encoding")
    te_values = headers.getlist("transfer-encoding")
    if te_values and (
        len(te_values) != 1 or te_values[0].strip(" \t").lower() != "chunked"
    ):
        raise ApiRequestError("unsupported_content_encoding")


def _parse_json_content_length(
    headers: Headers,
    *,
    required: bool,
    max_bytes: int,
) -> int | None:
    values = headers.getlist("content-length")
    if not values:
        return None
    if headers.getlist("transfer-encoding") or len(values) != 1:
        raise ApiRequestError("invalid_content_length")
    raw = values[0].strip(" \t")
    if _CONTENT_LENGTH_RE.fullmatch(raw) is None:
        raise ApiRequestError("invalid_content_length")
    length = int(raw)
    if length > max_bytes:
        raise ApiRequestError("request_too_large")
    if length == 0 and required:
        raise ApiRequestError("invalid_json")
    return length


async def _stream_bounded_bytes(
    request: Request,
    *,
    max_bytes: int,
    expected_length: int | None,
) -> bytes:
    buf = bytearray()
    disconnected = False
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            next_len = len(buf) + len(chunk)
            if next_len > max_bytes:
                buf.clear()
                raise ApiRequestError("request_too_large")
            if expected_length is not None and next_len > expected_length:
                buf.clear()
                raise ApiRequestError("invalid_content_length")
            buf.extend(chunk)
    except ClientDisconnect:
        buf.clear()
        disconnected = True
    if disconnected:
        raise ApiRequestError("incomplete_body")
    if expected_length is not None and len(buf) != expected_length:
        buf.clear()
        raise ApiRequestError("incomplete_body")
    payload = bytes(buf)
    buf.clear()
    return payload


async def _read_json_object(
    request: Request,
    *,
    required: bool,
    max_bytes: int = MAX_JSON_BODY_BYTES,
) -> dict[str, Any] | None:
    _validate_json_transfer_headers(request.headers)
    has_ct = bool(request.headers.getlist("content-type"))
    if required or has_ct:
        _validate_json_content_type(request.headers)
    expected_length = _parse_json_content_length(
        request.headers, required=required or has_ct, max_bytes=max_bytes
    )
    raw = await _stream_bounded_bytes(
        request, max_bytes=max_bytes, expected_length=expected_length
    )
    if not raw:
        if required or has_ct:
            raise ApiRequestError("invalid_json")
        return None
    if not has_ct:
        raise ApiRequestError("unsupported_media_type")
    return _decode_strict_json_object(raw)


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise _DuplicateJsonKeyError()
        out[key] = value
    return out


def _reject_json_constant(_value: str) -> Any:
    raise ValueError("non-standard json constant")


def _decode_strict_json_object(raw: bytes) -> dict[str, Any]:
    failed = False
    parsed: Any = None
    try:
        text = raw.decode("utf-8", errors="strict")
        parsed = json.loads(
            text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except UnicodeDecodeError, ValueError, RecursionError:
        failed = True
    if failed or type(parsed) is not dict:
        raise ApiRequestError("invalid_json")
    return parsed


def _validate_body_version(value: Any) -> int:
    if type(value) is not int or not (1 <= value <= MAX_VERSION):
        raise ApiRequestError("invalid_version")
    return value


def _resolve_expected_version(*versions: int | None) -> int:
    present = [ver for ver in versions if ver is not None]
    if not present or len(set(present)) != 1:
        raise ApiRequestError("invalid_version")
    return present[0]


def _extract_version_only_body(body: dict[str, Any] | None) -> int | None:
    if body is None:
        return None
    if any(key not in _VERSION_ONLY_KEYS for key in body):
        raise DomainValidationError("unknown_field")
    if "expected_version" not in body:
        return None
    return _validate_body_version(body["expected_version"])


def _parse_patch_payload(
    body: dict[str, Any],
    *,
    header_version: int | None,
) -> tuple[int, DocumentCorrection]:
    body_version = (
        _validate_body_version(body["expected_version"])
        if "expected_version" in body
        else None
    )
    expected_version = _resolve_expected_version(header_version, body_version)
    patch_fields = {k: v for k, v in body.items() if k != "expected_version"}
    correction = DocumentCorrection.from_mapping(patch_fields)
    return expected_version, correction


def _parse_purge_payload(
    body: dict[str, Any],
    *,
    header_version: int | None,
) -> tuple[int, str]:
    if any(key not in _PURGE_BODY_KEYS for key in body):
        raise DomainValidationError("unknown_field")
    body_version = (
        _validate_body_version(body["expected_version"])
        if "expected_version" in body
        else None
    )
    expected_version = _resolve_expected_version(header_version, body_version)
    confirmation = body.get("confirmation")
    if type(confirmation) is not str or not (
        1 <= len(confirmation) <= len("purge:doc_") + 32 and confirmation.isascii()
    ):
        raise DomainValidationError("invalid_purge_confirmation")
    return expected_version, confirmation


def _ensure_ready(store: DocumentStore) -> None:
    readiness = store.readiness()
    if readiness != "ready":
        raise VaultNotReadyError(readiness)


def _list_documents_sync(store: DocumentStore, raw_query: bytes) -> DocumentListPage:
    _ensure_ready(store)
    query = parse_list_query(raw_query)
    return store.list_documents(query)


def _get_document_sync(
    store: DocumentStore, doc_id: str, raw_query: bytes
) -> DocumentDetail:
    _ensure_ready(store)
    _require_empty_query(raw_query)
    return store.get_document(doc_id)


def _get_document_text_sync(
    store: DocumentStore, doc_id: str, raw_query: bytes
) -> DocumentTextRange:
    _ensure_ready(store)
    page, offset, limit = parse_text_query(raw_query)
    return store.get_document_text(doc_id, page=page, offset=offset, limit=limit)


def _load_raw_document_sync(
    store: DocumentStore, doc_id: str, raw_query: bytes
) -> tuple[str, str, int, bytes]:
    _ensure_ready(store)
    _require_empty_query(raw_query)
    record = store.open_document(doc_id)
    if (
        record.summary.mime not in SAFE_MIME_EXTENSIONS
        or len(record.original) > MAX_DOCUMENT_BYTES
    ):
        raise VaultCorruptionError()
    return (
        record.summary.id,
        record.summary.mime,
        record.summary.version,
        record.original,
    )


def _byte_range(headers: Headers, size: int, etag: str) -> tuple[int, int] | None:
    """Return an exclusive-end interval, or None for a full response."""
    ranges = headers.getlist("range")
    if not ranges:
        return None
    if_range = headers.getlist("if-range")
    if if_range and if_range != [etag]:
        return None  # No date validator; only the current strong tag matches.
    if len(ranges) != 1 or len(ranges[0]) > 64:
        raise ApiRequestError("invalid_range")
    match = _RANGE_RE.fullmatch(ranges[0].strip(" \t"))
    if match is None:
        raise ApiRequestError("invalid_range")
    first, last = match.groups()
    if first:
        start = int(first)
        end = min(int(last) + 1, size) if last else size
    elif last:
        start, end = max(0, size - int(last)), size
    else:
        raise ApiRequestError("invalid_range")
    if start >= end:
        raise ApiRequestError("invalid_range")
    return start, end


async def _iter_memory_chunks(
    payload: bytes, start: int, end: int
) -> AsyncIterator[bytes]:
    for offset in range(start, end, RAW_STREAM_CHUNK_BYTES):
        yield payload[offset : min(offset + RAW_STREAM_CHUNK_BYTES, end)]


async def list_documents(request: Request) -> JSONResponse:
    """List or exact-search encrypted documents with strict query validation."""
    store: DocumentStore = request.app.state.store
    raw_query: bytes = request.scope.get("query_string", b"")
    page = await asyncio.to_thread(_list_documents_sync, store, raw_query)
    return _json_response(page.to_dict())


async def get_document(id: str, request: Request) -> JSONResponse:
    """Return one document's decrypted public metadata and operational state."""
    store: DocumentStore = request.app.state.store
    raw_query: bytes = request.scope.get("query_string", b"")
    detail = await asyncio.to_thread(_get_document_sync, store, id, raw_query)
    return _json_response(detail.to_dict(), version=detail.version)


async def get_document_text(id: str, request: Request) -> JSONResponse:
    """Return a bounded page/offset/character slice of decrypted OCR text."""
    store: DocumentStore = request.app.state.store
    raw_query: bytes = request.scope.get("query_string", b"")
    text_range = await asyncio.to_thread(_get_document_text_sync, store, id, raw_query)
    return _json_response(text_range.to_dict(), version=text_range.version)


async def get_document_raw(id: str, request: Request) -> Response:
    """Fully decrypt/authenticate the original before streaming bounded memory."""
    store: DocumentStore = request.app.state.store
    raw_query: bytes = request.scope.get("query_string", b"")
    doc_id, mime, version, raw_bytes = await asyncio.to_thread(
        _load_raw_document_sync, store, id, raw_query
    )
    size = len(raw_bytes)
    try:
        interval = _byte_range(request.headers, size, format_etag(version))
    except ApiRequestError as exc:
        status, detail = API_REQUEST_ERROR_RESPONSES[exc.code]
        return JSONResponse(
            {"code": exc.code, "detail": detail},
            status_code=status,
            headers={**NO_STORE_HEADERS, "Content-Range": f"bytes */{size}"},
        )
    start, end = interval or (0, size)
    headers = raw_response_headers(doc_id, mime, version, end - start)
    headers["Accept-Ranges"] = "bytes"
    if interval is not None:
        headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
    return StreamingResponse(
        _iter_memory_chunks(raw_bytes, start, end),
        status_code=206 if interval is not None else 200,
        media_type=mime,
        headers=headers,
    )


async def patch_document(id: str, request: Request) -> JSONResponse:
    """Apply a CAS-versioned metadata correction and reindex blind terms."""
    store: DocumentStore = request.app.state.store
    await asyncio.to_thread(_ensure_ready, store)
    _require_empty_query(request.scope.get("query_string", b""))
    header_version = parse_if_match_version(request.headers)
    body = await _read_json_object(request, required=True)
    assert body is not None
    expected_version, correction = _parse_patch_payload(
        body, header_version=header_version
    )
    detail = await asyncio.to_thread(
        store.correct_document,
        id,
        expected_version=expected_version,
        correction=correction,
    )
    return _json_response(detail.to_dict(), version=detail.version)


async def reprocess_document(id: str, request: Request) -> JSONResponse:
    """Queue a CAS-versioned reprocess job and wake the runner only after commit."""
    store: DocumentStore = request.app.state.store
    runner: ProcessingRunner = request.app.state.runner
    await asyncio.to_thread(_ensure_ready, store)
    _require_empty_query(request.scope.get("query_string", b""))
    header_version = parse_if_match_version(request.headers)
    body = await _read_json_object(request, required=False)
    body_version = _extract_version_only_body(body)
    expected_version = _resolve_expected_version(header_version, body_version)

    def commit_and_wake() -> ReprocessReceipt:
        receipt = store.reprocess_document(id, expected_version=expected_version)
        runner.wake()
        return receipt

    receipt = await asyncio.to_thread(commit_and_wake)
    return _json_response(
        receipt.to_dict(),
        status_code=202,
        version=receipt.document.version,
    )


async def trash_document(id: str, request: Request) -> JSONResponse:
    """Move an active document to reversible encrypted trash with CAS checking."""
    store: DocumentStore = request.app.state.store
    await asyncio.to_thread(_ensure_ready, store)
    query_version = parse_delete_query_version(request.scope.get("query_string", b""))
    header_version = parse_if_match_version(request.headers)
    body = await _read_json_object(request, required=False)
    body_version = _extract_version_only_body(body)
    version = _resolve_expected_version(query_version, header_version, body_version)
    summary = await asyncio.to_thread(
        store.trash_document,
        id,
        expected_version=version,
    )
    return _json_response(serialize_summary(summary), version=summary.version)


async def restore_document(id: str, request: Request) -> JSONResponse:
    """Restore a trashed document to active state with CAS checking."""
    store: DocumentStore = request.app.state.store
    await asyncio.to_thread(_ensure_ready, store)
    _require_empty_query(request.scope.get("query_string", b""))
    header_version = parse_if_match_version(request.headers)
    body = await _read_json_object(request, required=False)
    body_version = _extract_version_only_body(body)
    expected_version = _resolve_expected_version(header_version, body_version)
    summary = await asyncio.to_thread(
        store.restore_document,
        id,
        expected_version=expected_version,
    )
    return _json_response(serialize_summary(summary), version=summary.version)


async def purge_document(id: str, request: Request) -> JSONResponse:
    """Permanently purge a trashed document given exact confirmation token + version."""
    store: DocumentStore = request.app.state.store
    await asyncio.to_thread(_ensure_ready, store)
    _require_empty_query(request.scope.get("query_string", b""))
    header_version = parse_if_match_version(request.headers)
    body = await _read_json_object(request, required=True)
    assert body is not None
    expected_version, confirmation = _parse_purge_payload(
        body, header_version=header_version
    )
    receipt = await asyncio.to_thread(
        store.purge_document,
        id,
        expected_version=expected_version,
        confirmation=confirmation,
    )
    return _json_response(receipt.to_dict())


def tax_export_response_headers(year: int) -> dict[str, str]:
    """Build safe, generic, non-cacheable headers for streamed tax ZIP export."""
    filename = safe_tax_download_filename(year)
    return {
        "Cache-Control": "no-store",
        "Content-Disposition": f'attachment; filename="{filename}"',
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox",
    }


def parse_tax_year_param(raw_year: str) -> int:
    """Strictly parse a 4-digit calendar tax year path parameter."""
    if type(raw_year) is not str or _FOUR_DIGIT_RE.fullmatch(raw_year) is None:
        raise DomainValidationError("invalid_tax_year")
    return validate_tax_year(int(raw_year))


def _tax_summary_value_error(key: str) -> VaultError:
    if key == "bucket":
        return DomainValidationError("invalid_filter")
    return DomainValidationError("invalid_pagination")


def parse_tax_summary_query(raw_query: bytes) -> tuple[int, TaxBucket | None, int]:
    """Strictly parse optional `?limit=&bucket=&offset=` on `GET /documents/api/tax/{year}`."""
    page_err = lambda: DomainValidationError("invalid_pagination")
    parsed = _parse_query_map(
        raw_query,
        allowed_keys=_TAX_SUMMARY_QUERY_KEYS,
        value_error_for_key=_tax_summary_value_error,
    )
    if "offset" in parsed and "bucket" not in parsed:
        raise ApiRequestError("invalid_query")
    limit = (
        validate_tax_summary_limit(
            _parse_strict_int(
                parsed["limit"], pattern=_POS_SMALL_INT_RE, error_factory=page_err
            )
        )
        if "limit" in parsed
        else DEFAULT_TAX_SUMMARY_LIMIT
    )
    bucket = validate_tax_bucket(parsed["bucket"]) if "bucket" in parsed else None
    offset = (
        validate_tax_summary_offset(
            _parse_strict_int(
                parsed["offset"], pattern=_NONNEG_INT_RE, error_factory=page_err
            )
        )
        if "offset" in parsed
        else 0
    )
    return limit, bucket, offset


def parse_tax_export_query(raw_query: bytes) -> bool:
    """Strictly parse optional `?acknowledge_review_gaps=true|false` on tax export."""
    query_err = lambda: ApiRequestError("invalid_query")
    parsed = _parse_query_map(
        raw_query,
        allowed_keys=_TAX_EXPORT_QUERY_KEYS,
        value_error_for_key=lambda _k: query_err(),
    )
    if "acknowledge_review_gaps" not in parsed:
        return False
    raw_ack = parsed["acknowledge_review_gaps"]
    if raw_ack == "true":
        return True
    if raw_ack == "false":
        return False
    raise ApiRequestError("invalid_query")


def _get_tax_summary_sync(
    store: DocumentStore, raw_year: str, raw_query: bytes
) -> TaxYearSummary:
    _ensure_ready(store)
    year = parse_tax_year_param(raw_year)
    limit, bucket, offset = parse_tax_summary_query(raw_query)
    return build_tax_year_summary(
        store, year, limit=limit, bucket=bucket, offset=offset
    )


def _open_entry_original_into(
    store: DocumentStore, entry: TaxExportEntry, original_box: list[bytes | None]
) -> None:
    """Decrypt one entry's original into `original_box` and return nothing.

    A pool thread keeps its finished work item (and so its return value) until
    the OS schedules it again. Returning `None` means a preempted worker never
    pins a decrypted original while the stream moves on to the next entry.
    """
    original_box[0] = store.open_original_for_version(
        entry.document_id,
        expected_version=entry.version,
        expected_mime=entry.mime,
    )


def _prepare_tax_export_sync(
    store: DocumentStore,
    raw_year: str,
    raw_query: bytes,
    original_box: list[bytes | None],
) -> TaxExportPlan:
    _ensure_ready(store)
    year = parse_tax_year_param(raw_year)
    ack = parse_tax_export_query(raw_query)
    try:
        plan = plan_tax_export(store, year, acknowledge_review_gaps=ack)
    except TaxExportBlockedError as exc:
        raise ApiRequestError(exc.code) from None
    if plan.entries:
        _open_entry_original_into(store, plan.entries[0], original_box)
    return plan


async def _load_entry_original(
    store: DocumentStore,
    plan: TaxExportPlan,
    idx: int,
    original_box: list[bytes | None],
) -> bytes:
    if idx != 0 or original_box[0] is None:
        await asyncio.to_thread(
            _open_entry_original_into, store, plan.entries[idx], original_box
        )
    original = original_box[0]
    original_box[0] = None
    assert original is not None
    return original


async def _iter_tax_zip_stream(
    store: DocumentStore,
    plan: TaxExportPlan,
    original_box: list[bytes | None],
) -> AsyncIterator[bytes]:
    """Stream ZIP_STORED entries + `index.csv` with <=1 decrypted original in memory."""
    writer = StreamingZipWriter(
        max_entries=max(1, len(plan.entries) + 1),
        max_archive_bytes=plan.max_archive_bytes,
        max_cd_bytes=plan.max_cd_bytes,
    )
    current: bytes | None = None
    active_iter: Iterator[bytes] | None = None
    try:
        for idx, entry in enumerate(plan.entries):
            current = await _load_entry_original(store, plan, idx, original_box)
            active_iter = writer.stream_bytes(
                entry.entry_name, current, created_at=entry.created_at
            )
            for chunk in active_iter:
                yield chunk
            active_iter.close()
            active_iter = None
            current = None

        active_iter = writer.stream_chunks(
            TAX_INDEX_ENTRY_NAME,
            iter_tax_index_csv_chunks(plan.entries),
            created_at=plan.index_timestamp,
        )
        for chunk in active_iter:
            yield chunk
        active_iter.close()
        active_iter = None

        active_iter = writer.finish()
        for chunk in active_iter:
            yield chunk
        active_iter.close()
        active_iter = None
    finally:
        original_box[0] = None
        current = None
        if active_iter is not None:
            active_iter.close()
        writer.close()


async def get_tax_summary(year: str, request: Request) -> JSONResponse:
    """Return exact annual tax bucket counts and bounded deterministic rows."""
    store: DocumentStore = request.app.state.store
    raw_query: bytes = request.scope.get("query_string", b"")
    summary = await asyncio.to_thread(_get_tax_summary_sync, store, year, raw_query)
    return _json_response(summary.to_dict())


async def export_tax_packet(year: str, request: Request) -> Response:
    """Stream an on-demand ZIP_STORED annual tax packet without temp files or artifacts."""
    store: DocumentStore = request.app.state.store
    raw_query: bytes = request.scope.get("query_string", b"")
    original_box: list[bytes | None] = [None]
    plan = await asyncio.to_thread(
        _prepare_tax_export_sync, store, year, raw_query, original_box
    )
    return _ClosingStreamingResponse(
        _iter_tax_zip_stream(store, plan, original_box),
        status_code=200,
        media_type="application/zip",
        headers=tax_export_response_headers(plan.tax_year),
    )


def register_document_routes(application: FastAPI, *, prefix: str) -> None:
    """Mount the strict R2 document and R6 tax routes without changing intake."""
    documents = f"{prefix}/documents"
    detail = f"{documents}/{{id}}"
    trash = f"{prefix}/trash/{{id}}"
    tax = f"{prefix}/tax/{{year}}"
    application.add_api_route(documents, list_documents, methods=["GET"])
    application.add_api_route(detail, get_document, methods=["GET"])
    application.add_api_route(f"{detail}/text", get_document_text, methods=["GET"])
    application.add_api_route(f"{detail}/raw", get_document_raw, methods=["GET"])
    application.add_api_route(detail, patch_document, methods=["PATCH"])
    application.add_api_route(
        f"{detail}/reprocess", reprocess_document, methods=["POST"], status_code=202
    )
    application.add_api_route(detail, trash_document, methods=["DELETE"])
    application.add_api_route(f"{trash}/restore", restore_document, methods=["POST"])
    application.add_api_route(trash, purge_document, methods=["DELETE"])
    application.add_api_route(tax, get_tax_summary, methods=["GET"])
    application.add_api_route(f"{tax}/export", export_tax_packet, methods=["GET"])
