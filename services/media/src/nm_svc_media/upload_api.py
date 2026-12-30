"""Browser upload and library routes (`/media/api/uploads`, `/media/api/library`).

The app-wide `RequestGuard` (installed by `install_guard`) refuses disallowed
mutations from headers before any ASGI `receive()`. These handlers then validate
framing and admission before reading a single body byte, read bodies only through
counted bounded slices, and run every blocking step in a worker thread. A PATCH body
is owned by a separate task (not the HTTP task), so a disconnect or cancellation still
joins the writer and settles the durable offset before the owner lock is released.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import sqlite3
import time
from asyncio import to_thread
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

from . import storage
from .config import MediaConfig
from .links import item_url
from .model import (
    CandidateDetailRecord,
    candidate_can_manual_import,
    candidate_display_name,
)
from .removals import removable
from .uploads import (
    MAX_CHUNK_BYTES,
    WRITE_SLICE_BYTES,
    ChunkWriter,
    UploadAuthority,
    UploadError,
    UploadView,
    validate_client_id,
    validate_upload_id,
    validate_upload_name,
    validate_upload_size,
)

logger = logging.getLogger("nm_core.media")

MAX_CREATE_BODY_BYTES = 4096
RECEIVE_IDLE_SECONDS = 60.0
CHUNK_TOTAL_SECONDS = 600.0
DEFAULT_LIBRARY_LIMIT = 30
MAX_LIBRARY_LIMIT = 100
_DECIMAL = re.compile(r"0|[1-9][0-9]{0,15}")
_CURSOR = re.compile(r"[A-Za-z0-9_-]{1,200}")

_OWNERS: set[asyncio.Task] = set()


def _bad(code: str = "bad_request", status: int = 400) -> UploadError:
    return UploadError(status, code, "Bad request.")


def _single(request: Request, name: str) -> str | None:
    values = request.headers.getlist(name)
    if len(values) > 1:
        raise _bad("duplicate_header")
    return values[0] if values else None


def _decimal(raw: str | None, *, missing: UploadError) -> int:
    if raw is None:
        raise missing
    if not _DECIMAL.fullmatch(raw):
        raise _bad("invalid_header")
    return int(raw)


def _require_identity_coding(request: Request) -> None:
    coding = _single(request, "content-encoding")
    if coding is not None and coding.strip().lower() != "identity":
        raise UploadError(
            415, "unsupported_encoding", "Content coding is not supported."
        )


def _require_type(request: Request, expected: str) -> None:
    ctype = _single(request, "content-type")
    if ctype is None or ctype.split(";")[0].strip().lower() != expected:
        raise UploadError(415, "unsupported_media_type", "Unsupported content type.")


def parse_chunk_headers(request: Request) -> tuple[int, int]:
    """Pre-receive PATCH framing: singleton decimal `Upload-Offset` / `Upload-Length`."""
    _require_type(request, "application/octet-stream")
    _require_identity_coding(request)
    offset = _decimal(_single(request, "upload-offset"), missing=_bad("missing_offset"))
    length = _decimal(
        _single(request, "upload-length"),
        missing=UploadError(411, "length_required", "Chunk length is required."),
    )
    if length < 1:
        raise _bad("invalid_header")
    if length > MAX_CHUNK_BYTES:
        raise UploadError(413, "chunk_too_large", "Chunk is too large.")
    content_length = _single(request, "content-length")
    if content_length is not None:
        if _single(request, "transfer-encoding") is not None:
            raise _bad("ambiguous_framing")
        if _decimal(content_length, missing=_bad()) != length:
            raise _bad("body_length_mismatch")
    return offset, length


async def _read_bounded(request: Request, limit: int) -> bytes:
    content_length = _single(request, "content-length")
    if content_length is not None and _decimal(content_length, missing=_bad()) > limit:
        raise UploadError(413, "body_too_large", "Request body is too large.")
    buf = bytearray()
    async for part in request.stream():
        if len(buf) + len(part) > limit:
            raise UploadError(413, "body_too_large", "Request body is too large.")
        buf += part
    return bytes(buf)


def _view_json(row) -> dict:
    from .uploads import view_of

    return asdict(view_of(row))


def _encode_cursor(after: tuple[str, str] | None) -> str | None:
    if after is None:
        return None
    raw = f"{after[0]}|{after[1]}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(raw: str | None) -> tuple[str, str] | None:
    if raw is None or raw == "":
        return None
    if not _CURSOR.fullmatch(raw):
        raise _bad("invalid_cursor")
    try:
        text = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()
    except ValueError:
        raise _bad("invalid_cursor") from None
    seen, _, cid = text.partition("|")
    if not re.fullmatch(r"[0-9a-f]{32}", cid) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T[0-9:.]+Z", seen
    ):
        raise _bad("invalid_cursor")
    return seen, cid


def _issue(detail: CandidateDetailRecord, removal: str | None) -> str | None:
    if removal is not None:
        return "media_changed" if removal == "conflict" else "removal_pending"
    cand = detail.candidate
    if cand.state == "blocked_space":
        return "space_reserve"
    if cand.state in storage.REVIEW_SECTION_STATES:
        return cand.review_reason or cand.state
    return None


def incomplete_row(row: storage.IncompleteUpload) -> dict:
    """A held or aborted upload file in `incoming/`: never imported, no actions here."""
    return {
        "id": row.id,
        "title": row.name,
        "year": None,
        "state": "incomplete",
        "issue": None,
        "version": 0,
        "can_manual_import": False,
        "link_state": None,
        "jellyfin_url": None,
    }


def library_row(
    row: tuple[CandidateDetailRecord, str | None, str | None]
    | storage.IncompleteUpload,
    cfg: MediaConfig,
) -> dict:
    if isinstance(row, storage.IncompleteUpload):
        return incomplete_row(row)
    detail, item_id, removal = row
    cand = detail.candidate
    imported = detail.import_record
    if cand.state == "imported":
        state = "imported"
    elif cand.state in storage.REVIEW_SECTION_STATES:
        state = "review"
    else:
        state = "importing"
    title = (
        imported.title
        if imported is not None
        else cand.proposed_title or cand.parsed_title or candidate_display_name(cand)
    )
    year = (
        imported.year
        if imported is not None
        else cand.proposed_year
        if cand.proposed_title
        else cand.parsed_year
    )
    link_state = None
    url = None
    if state == "imported" and removal is None:
        if cfg.jellyfin_web_url_state != "configured":
            link_state = "unavailable"
        else:
            url = item_url(cfg.jellyfin_web_url, item_id)
            link_state = "ready" if url is not None else "pending"
    return {
        "id": cand.id,
        "title": title,
        "year": year,
        "state": state,
        "issue": _issue(detail, removal),
        "version": cand.version,
        "can_manual_import": removal is None
        and candidate_can_manual_import(cand, detail.plan),
        "can_remove": removal != "conflict" and removable(detail) is not None,
        "link_state": link_state,
        "jellyfin_url": url,
    }


def build_upload_router(
    *,
    prefix: str,
    config_loader: Callable[[], MediaConfig],
    uploads: UploadAuthority,
    database: Path | None,
) -> APIRouter:
    api = APIRouter(prefix=prefix)

    @api.post("/uploads")
    async def create_upload(request: Request) -> JSONResponse:
        _require_type(request, "application/json")
        _require_identity_coding(request)
        raw = await _read_bounded(request, MAX_CREATE_BODY_BYTES)
        try:
            payload = json.loads(raw)
        except ValueError, RecursionError:
            raise _bad("invalid_json") from None
        if not isinstance(payload, dict) or set(payload) != {
            "client_id",
            "name",
            "size",
        }:
            raise _bad("invalid_json")
        client_id = validate_client_id(payload["client_id"])
        name = validate_upload_name(payload["name"])
        size = validate_upload_size(payload["size"])
        view, created = await to_thread(
            uploads.mutate, "create", client_id, name=name, size=size
        )
        return JSONResponse(asdict(view), status_code=201 if created else 200)

    @api.get("/uploads/{upload_id}")
    async def get_upload(upload_id: str) -> JSONResponse:
        clean = validate_upload_id(upload_id)
        row = await to_thread(storage_read, clean)
        if row is None:
            raise UploadError(
                404, "upload_not_found", "This upload is no longer available."
            )
        return JSONResponse(_view_json(row))

    def storage_read(upload_id: str):
        from .uploads import read_upload

        return read_upload(upload_id, database=database)

    @api.patch("/uploads/{upload_id}")
    async def patch_upload(upload_id: str, request: Request) -> JSONResponse:
        clean = validate_upload_id(upload_id)
        offset, length = parse_chunk_headers(request)
        owner = asyncio.get_running_loop().create_task(
            _own_chunk(uploads, request, clean, offset, length)
        )
        _OWNERS.add(owner)
        owner.add_done_callback(_OWNERS.discard)
        try:
            receipt = await asyncio.shield(owner)
        except asyncio.CancelledError:
            # The route is gone: ask the owner to stop receiving. It joins any in-flight
            # write or commit and settles the durable offset before releasing ownership.
            owner.cancel()
            raise
        # The reply is the commit's own receipt, built under ownership; nothing about
        # this PATCH is read again after the owner is released.
        return JSONResponse(asdict(receipt))

    @api.post("/uploads/{upload_id}/complete")
    async def complete_upload(upload_id: str, request: Request) -> JSONResponse:
        clean = validate_upload_id(upload_id)
        if await _read_bounded(request, 0):
            raise _bad()
        row = await to_thread(uploads.complete, clean)
        return JSONResponse(_view_json(row))

    @api.delete("/uploads/{upload_id}")
    async def delete_upload(upload_id: str, request: Request) -> Response:
        clean = validate_upload_id(upload_id)
        if await _read_bounded(request, 0):
            raise _bad()
        await to_thread(uploads.mutate, "cancel", clean)
        return Response(status_code=204)

    @api.delete("/uploads/by-client/{client_id}")
    async def delete_upload_by_client(client_id: str, request: Request) -> Response:
        """Abort whatever this client UUID admitted, without admitting or finishing it."""
        clean = validate_client_id(client_id)
        if await _read_bounded(request, 0):
            raise _bad()
        await to_thread(uploads.mutate, "cancel_client", clean)
        return Response(status_code=204)

    @api.get("/library")
    async def library(
        review_after: str | None = None,
        library_after: str | None = None,
        limit: int = DEFAULT_LIBRARY_LIMIT,
    ) -> JSONResponse:
        if type(limit) is not int or not 1 <= limit <= MAX_LIBRARY_LIMIT:
            raise _bad("invalid_limit")
        r_after = _decode_cursor(review_after)
        l_after = _decode_cursor(library_after)
        cfg = await to_thread(config_loader)

        def _read():
            review = storage.list_library_section(
                storage.REVIEW_SECTION_STATES,
                after=r_after,
                limit=limit,
                with_incomplete=True,
                database=database,
            )
            lib = storage.list_library_section(
                storage.LIBRARY_SECTION_STATES,
                after=l_after,
                limit=limit,
                database=database,
            )
            return review, lib

        (r_rows, r_next), (l_rows, l_next) = await to_thread(_read)
        home = (
            cfg.jellyfin_web_url if cfg.jellyfin_web_url_state == "configured" else None
        )
        return JSONResponse(
            {
                "review": {
                    "items": [library_row(r, cfg) for r in r_rows],
                    "next_after": _encode_cursor(r_next),
                },
                "library": {
                    "items": [library_row(r, cfg) for r in l_rows],
                    "next_after": _encode_cursor(l_next),
                },
                "jellyfin_home_url": home,
            }
        )

    return api


async def _join(fn, *args, release=None, **kwargs):
    """Run one blocking step; a cancellation waits for the step to finish, then raises.

    The fd, the stage file, and the owner lock are never touched by a settle step while
    an earlier write or commit is still running in its thread. `release` disposes of a
    result produced after the caller was canceled. An exception of the step itself is
    dropped there: the settle step decides from durable state.
    """
    fut = asyncio.ensure_future(to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        while not fut.done():
            try:
                await asyncio.wait({fut})
            except asyncio.CancelledError:
                continue
        if not fut.cancelled() and fut.exception() is None and release is not None:
            await to_thread(
                release, fut.result()
            )  # e.g. close a writer nobody will use
        raise


async def _own_chunk(
    uploads: UploadAuthority,
    request: Request,
    upload_id: str,
    offset: int,
    length: int,
) -> UploadView:
    """Owner task: the writer keeps the authority's lifetime until it is joined and
    settled; no body byte is received before the chunk intent is admitted. Returns the
    commit's receipt."""
    writer: ChunkWriter | None = None
    committed = False
    try:
        writer = await _join(
            uploads.mutate,
            "chunk",
            upload_id,
            offset=offset,
            length=length,
            release=lambda w: w.close(committed=False),
        )
        deadline = time.monotonic() + CHUNK_TOTAL_SECONDS
        stream = request.stream().__aiter__()
        pending = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UploadError(408, "chunk_timeout", "The chunk took too long.")
            try:
                part = await asyncio.wait_for(
                    stream.__anext__(), min(RECEIVE_IDLE_SECONDS, remaining)
                )
            except StopAsyncIteration:
                break
            except TimeoutError:
                raise UploadError(
                    408, "chunk_timeout", "The chunk took too long."
                ) from None
            if not part:
                continue
            if writer.written + len(pending) + len(part) > length:
                raise UploadError(
                    400, "body_length_mismatch", "Chunk size did not match."
                )
            pending += part
            while len(pending) >= WRITE_SLICE_BYTES:
                piece = bytes(pending[:WRITE_SLICE_BYTES])
                del pending[:WRITE_SLICE_BYTES]
                await _join(writer.write, piece)
        if pending:
            await _join(writer.write, bytes(pending))
        receipt = await _join(writer.commit)
        committed = True
        return receipt
    except ClientDisconnect:
        raise UploadError(400, "client_disconnected", "Upload interrupted.") from None
    except sqlite3.Error:
        raise UploadError(
            503, "media_unavailable", "Media storage is not available."
        ) from None
    finally:
        if writer is not None:
            await _join(writer.close, committed=committed)
