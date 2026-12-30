"""Browser upload and library routes (`/media/api/uploads`, `/media/api/library`).

The app-wide `RequestGuard` (installed by `install_guard`) refuses disallowed
mutations from headers before any ASGI `receive()`. These handlers then validate
framing and admission before reading a single body byte, read bodies only through
counted bounded slices, and run every blocking step in a worker thread. A PATCH body
is owned by a separate task (not the HTTP task), so a disconnect or cancellation still
joins the writer and settles the durable offset before the body slot is released.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import posixpath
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
    MAX_DETAIL_FILES,
    CandidateDetailRecord,
    CandidateRecord,
    candidate_display_name,
    proposed_target,
    safe_display_name,
)
from .removals import UPLOAD_VERSION, removable
from .uploads import (
    MAX_CHUNK_BYTES,
    WRITE_SLICE_BYTES,
    ChunkWriter,
    UploadAuthority,
    UploadError,
    UploadView,
    read_view,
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


def _hold_issue(removal: str | None) -> str | None:
    if removal is None:
        return None
    return "media_changed" if removal == "conflict" else "removal_pending"


def _issue(detail: CandidateDetailRecord, removal: str | None) -> str | None:
    if removal is not None:
        return _hold_issue(removal)
    cand = detail.candidate
    if cand.state == "blocked_space":
        return "space_reserve"
    if cand.state in storage.REVIEW_SECTION_STATES:
        return cand.review_reason or cand.state
    return None


def waiting_row(row: storage.WaitingUpload) -> dict:
    """A completed upload C1 has not discovered yet: no candidate; it can be removed."""
    return {
        "id": row.id,
        "title": row.name,
        "year": None,
        "state": "waiting",
        "issue": _hold_issue(row.removal),
        "version": UPLOAD_VERSION,
        "can_remove": row.removal != "conflict",
        "file_count": 1,
        "total_bytes": row.size,
        "link_state": None,
        "jellyfin_url": None,
        "folder": None,
        "imported_at": None,
        "files": [],
        "files_truncated": False,
        "delivery_problems": [],
    }


def _delivery_problems(detail: CandidateDetailRecord) -> list[dict]:
    """Each post-import delivery still pending after a failed attempt, with its next retry."""
    return [
        {
            "kind": item.kind,
            "code": item.last_error_code,
            "next_attempt_at": item.next_attempt_at,
        }
        for item in detail.deliveries
        if item.state == "pending" and item.last_error_code is not None
    ]


def _library_folder(detail: CandidateDetailRecord) -> str | None:
    """`Movies/<folder>`: the directory of the imported or planned video."""
    target = proposed_target(detail)
    return None if target is None else posixpath.dirname(target)


def _row_files(cand: CandidateRecord) -> list[dict]:
    """The video first, then subtitles by name, so a row reads the same every poll."""
    names = sorted(
        (f.kind != "video", safe_display_name(f.current_relpath), f.kind)
        for f in cand.files
    )
    return [{"kind": kind, "name": name} for _, name, kind in names[:MAX_DETAIL_FILES]]


def library_row(
    row: tuple[CandidateDetailRecord, str | None, str | None] | storage.WaitingUpload,
    cfg: MediaConfig,
) -> dict:
    if isinstance(row, storage.WaitingUpload):
        return waiting_row(row)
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
        "can_remove": removal != "conflict" and removable(detail) is not None,
        "file_count": len(cand.files),
        "total_bytes": sum(f.size for f in cand.files),
        "link_state": link_state,
        "jellyfin_url": url,
        # Review rows open their pane, which shows all of this; other rows show it inline.
        "folder": None if state == "review" else _library_folder(detail),
        "imported_at": None if imported is None else imported.imported_at,
        "files": [] if state == "review" else _row_files(cand),
        "files_truncated": state != "review" and len(cand.files) > MAX_DETAIL_FILES,
        "delivery_problems": _delivery_problems(detail),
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
        view, created = await to_thread(uploads.create, client_id, name=name, size=size)
        return JSONResponse(asdict(view), status_code=201 if created else 200)

    @api.get("/uploads/{upload_id}")
    async def get_upload(upload_id: str) -> JSONResponse:
        clean = validate_upload_id(upload_id)
        view = await to_thread(read_view, clean, database=database)
        return JSONResponse(asdict(view))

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
            # write or commit and settles the durable offset before freeing the body slot.
            owner.cancel()
            raise
        # The reply is the commit's own receipt, read in its transaction; nothing about
        # this PATCH is read again after the body slot is freed.
        return JSONResponse(asdict(receipt))

    @api.post("/uploads/{upload_id}/complete")
    async def complete_upload(upload_id: str, request: Request) -> JSONResponse:
        clean = validate_upload_id(upload_id)
        if await _read_bounded(request, 0):
            raise _bad()
        view = await to_thread(uploads.complete, clean)
        return JSONResponse(asdict(view))

    @api.delete("/uploads/by-client/{client_id}")
    async def delete_upload_by_client(client_id: str, request: Request) -> Response:
        """Fence this client UUID as canceled (admitted or not) and drop its partial."""
        clean = validate_client_id(client_id)
        if await _read_bounded(request, 0):
            raise _bad()
        await to_thread(uploads.cancel, clean)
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
        root = None if cfg.root is None else str(cfg.root)

        def _read():
            review = storage.list_library_section(
                storage.REVIEW_SECTION_STATES,
                after=r_after,
                limit=limit,
                link_root=root,
                database=database,
            )
            lib = storage.list_library_section(
                storage.LIBRARY_SECTION_STATES,
                after=l_after,
                limit=limit,
                link_root=root,
                uploads_at=uploads.now_iso(),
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

    The fd, the partial, and the body slot are never touched by a settle step while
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
    """Owner task: the writer keeps the body slot until it is joined and
    settled; no body byte is received before the chunk intent is admitted. Returns the
    commit's receipt."""
    writer: ChunkWriter | None = None
    committed = False
    try:
        writer = await _join(
            uploads.chunk,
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
