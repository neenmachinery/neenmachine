"""Read-only capability delivery. Never dispatch to the artifacts API."""

import logging
import re
from contextlib import ExitStack
from urllib.parse import unquote_to_bytes

from fastapi import HTTPException, Response
from nm_core.pages import isolation_headers
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import PlainTextResponse

from .file_response import SingleRangeFileResponse

_LOG = logging.getLogger(__name__)
_STABLE = re.compile(rb"/([pa])/([0-9a-f]{32})(/?)")
_SNAPSHOT = re.compile(rb"/s/([A-Za-z0-9_-]{43})/(.*)", re.DOTALL)
_BAD_ESCAPE = re.compile(rb"%(?![0-9a-fA-F]{2})|%(?:2f|5c)", re.IGNORECASE)


async def _response(state, scope, stack):
    if scope["method"] not in {"GET", "HEAD"}:
        raise HTTPException(405, "Method not allowed", {"Allow": "GET, HEAD"})
    raw = scope.get("raw_path", b"")
    if match := _STABLE.fullmatch(raw):
        kind, key, slash = match.groups()
        if slash or kind == b"a":
            lookup = (
                state.publisher.page_token
                if kind == b"p"
                else state.publisher.preview_token
            )
            token = await state.run_storage(lookup, key.decode("ascii"))
            if token is None:
                raise HTTPException(404, "Not found")
        location = (
            f"/s/{token}/"
            if slash
            else f"/{kind.decode('ascii')}/{key.decode('ascii')}/"
        )
        return Response(
            status_code=302, headers={"Location": location, "Cache-Control": "no-store"}
        )

    match = _SNAPSHOT.fullmatch(raw)
    if match and not _BAD_ESCAPE.search(match[2]):
        try:
            path = unquote_to_bytes(match[2]).decode("utf-8") or "index.html"
        except UnicodeDecodeError:
            raise HTTPException(404, "Not found") from None
        pinned = await state.run_storage(
            stack.enter_context,
            state.publisher.open_snapshot(match[1].decode("ascii"), path),
        )
        if pinned is not None:
            row, file, info = pinned
            mime = row["mime"]
            if mime == "text/html":
                headers = {
                    "Content-Disposition": "inline",
                    "Cross-Origin-Resource-Policy": "cross-origin",
                }
            else:
                etag = f'"{row["sha256"]}"'
                headers = {
                    "ETag": etag,
                    "Cache-Control": "public, max-age=31536000, immutable",
                    "Access-Control-Allow-Origin": "null",
                    "Vary": "Origin",
                }
                if any(
                    value.strip().removeprefix("W/") in {etag, "*"}
                    for value in Headers(scope=scope)
                    .get("if-none-match", "")
                    .split(",")
                ):
                    return Response(status_code=304, headers=headers)
            return SingleRangeFileResponse(
                file, stat_result=info, headers={"Content-Type": mime, **headers}
            )
    raise HTTPException(404, "Not found")


async def deliver(state, scope, receive, send):
    policy = isolation_headers(state.pages_origin, state.app_origin)
    stack = ExitStack()
    started = False

    async def isolated(message):
        nonlocal started
        if message["type"] == "http.response.start":
            headers = MutableHeaders(scope=message)
            headers.update(policy)
            headers.setdefault("Cache-Control", "no-cache")
            await send(message)
            started = True
        elif message["type"] == "http.response.body" and scope["method"] == "HEAD":
            await send({**message, "body": b""})
        else:
            await send(message)

    try:
        try:
            response = await _response(state, scope, stack)
            await response(scope, receive, isolated)
        except HTTPException as error:
            await PlainTextResponse(error.detail, error.status_code, error.headers)(
                scope, receive, isolated
            )
        except Exception:  # noqa: BLE001
            # Tracebacks and request logs can disclose capability paths or metadata.
            _LOG.error("Pages delivery failed")
            if started:
                raise RuntimeError("Pages stream interrupted") from None
            await PlainTextResponse("Pages unavailable", 500)(scope, receive, isolated)
    finally:
        await state.run_storage(stack.close)
