"""Guarded JSON board interface and bounded PNG delivery."""

import json
import logging
import math
import re
from asyncio import get_running_loop, to_thread
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from nm_core.manifest import load_manifest
from nm_core.scheduler import scheduled
from nm_core.web import install_guard
from pydantic import BaseModel, ValidationError

from . import collaboration, migration, storage, trash
from .model import (
    MAX_INTEGER,
    Apply,
    Author,
    BoardError,
    BoardTitle,
    PresenceMetadata,
    Undo,
)
from .presence import Presence
from .render import font_manifest, render_png
from .scene import MAX_REQUEST_BYTES
from .stream import Notifier

logger = logging.getLogger("nm_core.board")
MAX_INTEGER_DIGITS = len(str(MAX_INTEGER))
manifest = load_manifest(Path(__file__).resolve().parents[2] / "service.toml")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await to_thread(font_manifest)
    try:
        cleanup = await to_thread(migration.migrate)
    except migration.MigrationError:
        raise
    except Exception:  # noqa: BLE001 - ASGI logs startup exceptions, including their causes.
        raise RuntimeError("board migration failed") from None
    loop = get_running_loop()
    app.state.presence = Presence(loop.time, loop.call_later)
    app.state.notifier = Notifier(app.state.presence)
    logger.info(
        "board startup ready: orphan_cleanup=%d schema=v4 integrity=ok foreign_keys=ok",
        len(cleanup),
    )
    try:
        async with scheduled(manifest):
            yield
    finally:
        app.state.notifier.close()
        app.state.presence.close()


app = FastAPI(lifespan=lifespan, openapi_url=None, redirect_slashes=False)
install_guard(app, manifest.name)
api = APIRouter(prefix="/board/api")
board = APIRouter(prefix="/boards/{board_id}")


@app.middleware("http")
async def no_store(request: Request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(BoardError)
async def board_error(request: Request, exc: BoardError):
    return JSONResponse(exc.body, status_code=exc.status)


def _validation_detail(errors: list[dict]) -> str:
    details = []
    for error in errors:
        location = ".".join(str(part) for part in error["loc"] if part != "body")
        details.append(f"{location}: {error['msg']}" if location else error["msg"])
    return "; ".join(details).encode("utf-8", "backslashreplace").decode()


@app.exception_handler(RequestValidationError)
async def request_error(request: Request, exc: RequestValidationError):
    return JSONResponse(
        {"code": "invalid_request", "detail": _validation_detail(exc.errors())},
        status_code=422,
    )


@app.exception_handler(Exception)
async def unexpected_error(request: Request, exc: Exception):
    logger.exception("unexpected board request failure", exc_info=exc)
    return JSONResponse(
        {"code": "internal_error", "detail": "board could not complete the request."},
        status_code=500,
        headers={"Cache-Control": "no-store"},
    )


def _author(request: Request) -> Author:
    logins = request.headers.getlist("tailscale-user-login")
    login = (logins[0] or None) if len(logins) == 1 else None
    claims = request.headers.getlist("x-neenmachine-author")
    if not claims:
        return Author(login or "local", login, "human")
    claim = claims[0].strip()
    if len(claims) != 1 or not 1 <= len(claim) <= 100 or not claims[0].isprintable():
        raise BoardError(
            422,
            "invalid_request",
            "X-Neenmachine-Author must be a single name of 1–100 printable characters.",
        )
    return Author(claim, login, "agent")


def _bounded_int(value: str) -> int:
    digits = value.removeprefix("-")
    if len(digits) > MAX_INTEGER_DIGITS:
        raise BoardError(
            422, "invalid_number", "JSON integers must fit in a signed 64-bit value."
        )
    number = int(value)
    if not -MAX_INTEGER <= number <= MAX_INTEGER:
        raise BoardError(
            422, "invalid_number", "JSON integers must fit in a signed 64-bit value."
        )
    return number


def _bounded_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise BoardError(422, "invalid_number", "JSON numbers must be finite.")
    return number


def _reject_constant(value: str) -> float:
    raise BoardError(422, "invalid_number", f"JSON constant {value} is not finite.")


class _DuplicateKey(ValueError):
    pass


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKey(key)
        result[key] = value
    return result


async def _mutation_payload[PayloadModel: BaseModel](
    request: Request, model: type[PayloadModel]
) -> PayloadModel:
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_REQUEST_BYTES:
            raise BoardError(
                413, "board_too_large", "board request exceeds the 2 MiB limit."
            )
        raw.extend(chunk)
    try:
        parsed = json.loads(
            raw.decode("utf-8"),
            parse_int=_bounded_int,
            parse_float=_bounded_float,
            parse_constant=_reject_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except BoardError:
        raise
    except _DuplicateKey as exc:
        raise BoardError(
            422,
            "invalid_request",
            f"request body contains duplicate key {exc.args[0].encode('utf-8', 'backslashreplace').decode()}.",
        ) from exc
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise BoardError(
            422, "invalid_request", "request body must be valid JSON."
        ) from exc
    if model is PresenceMetadata:
        try:
            json.dumps(parsed, ensure_ascii=False).encode()
        except UnicodeError as exc:
            raise BoardError(
                422, "invalid_request", "request body must be valid Unicode."
            ) from exc
    try:
        return model.model_validate(parsed)
    except ValidationError as exc:
        raise BoardError(
            422, "invalid_request", _validation_detail(exc.errors())
        ) from exc


def _json_only(request: Request) -> None:
    if (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        != "application/json"
    ):
        raise BoardError(
            415, "unsupported_media_type", "board mutations require application/json."
        )


Actor = Annotated[Author, Depends(_author)]
JsonOnly = Annotated[None, Depends(_json_only)]
Limit = Annotated[int, Query(ge=1, le=50)]
Offset = Annotated[int, Query(ge=0, le=MAX_INTEGER)]


class RenderQuery(BaseModel, extra="forbid"):
    revision: Annotated[int, Query(ge=0, le=MAX_INTEGER)]


@app.get("/board/healthz")
async def healthz():
    return {"status": "ok"}


def _single_query(request: Request) -> None:
    for name in request.query_params:
        if len(request.query_params.getlist(name)) != 1:
            raise BoardError(422, "invalid_request", f"{name}: must be supplied once")


def _require_loopback(request: Request) -> None:
    # Caddy always sets X-Forwarded-Host. Only direct loopback service callers use these reads.
    if "x-forwarded-host" in request.headers:
        raise BoardError(404, "event_not_found", "board activity event was not found.")


def _event_after(value: str) -> int:
    if re.fullmatch(r"0|[1-9][0-9]{0,18}", value) and int(value) <= MAX_INTEGER:
        return int(value)
    raise BoardError(
        400,
        "bad_cursor",
        f"after must be a canonical decimal integer from 0 to {MAX_INTEGER}.",
    )


def _event_limit(value: str) -> int:
    if re.fullmatch(r"[1-9][0-9]{0,2}", value):
        parsed = int(value)
        if 1 <= parsed <= storage.ACTIVITY_FEED_LIMIT:
            return parsed
    raise BoardError(
        422,
        "invalid_request",
        f"limit: must be an integer from 1 to {storage.ACTIVITY_FEED_LIMIT}",
    )


@api.get("/events")
def activity_events(
    request: Request,
    after: str = "0",
    limit: str = str(storage.ACTIVITY_FEED_LIMIT),
):
    _require_loopback(request)
    _single_query(request)
    return storage.list_activity_events(_event_after(after), _event_limit(limit))


@api.get("/events/{event_id}/context")
def activity_event_context(event_id: str, request: Request):
    _require_loopback(request)
    if not (
        re.fullmatch(r"[1-9][0-9]{0,18}", event_id) and int(event_id) <= MAX_INTEGER
    ):
        raise BoardError(404, "event_not_found", "board activity event was not found.")
    return storage.activity_event_context(int(event_id))


@api.get("/boards", dependencies=[Depends(_single_query)])
def boards(limit: Limit = 50, offset: Offset = 0):
    return collaboration.list_boards(limit, offset)


@api.post("/boards", status_code=201)
async def create_board(request: Request, author: Actor, content_type: JsonOnly):
    payload = await _mutation_payload(request, BoardTitle)
    return await to_thread(collaboration.create, payload.title, author)


@api.patch("/boards/{board_id}")
async def rename_board(
    board_id: str, request: Request, author: Actor, content_type: JsonOnly
):
    payload = await _mutation_payload(request, BoardTitle)
    return await app.state.notifier.rename(board_id, payload.title, author)


@api.delete("/boards/{board_id}")
async def trash_board(board_id: str):
    entry = await to_thread(trash.trash, board_id)
    app.state.presence.end_board(board_id, storage.trashed(board_id))
    return entry


@api.get("/trash", dependencies=[Depends(_single_query)])
def trash_entries(
    q: Annotated[str, Query(max_length=200)] = "", limit: Limit = 50, offset: Offset = 0
):
    return trash.entries(q, limit, offset)


@api.post("/trash/{board_id}/restore")
def restore_board(board_id: str):
    return trash.restore(board_id)


@api.delete("/trash/{board_id}", status_code=204)
def purge_board(board_id: str):
    trash.purge(board_id)
    return Response(status_code=204)


@board.get("/scene")
async def scene(board_id: str):
    return await to_thread(
        collaboration.scene, board_id, app.state.presence.snapshot(board_id)
    )


@board.get("/read")
async def read(board_id: str):
    return await to_thread(
        collaboration.read, board_id, app.state.presence.snapshot(board_id)
    )


async def _accepted(board_id, write, *args):
    result = await app.state.notifier.write(board_id, write, board_id, *args)
    return {key: value for key, value in result.items() if key != "elements"}


@board.post("/apply")
async def apply(board_id: str, request: Request, author: Actor, content_type: JsonOnly):
    payload = await _mutation_payload(request, Apply)
    await _agent_presence(board_id, payload.presence_id, author)
    return await _accepted(
        board_id, collaboration.apply, author, payload.operations, payload.summary
    )


@board.post("/operations/{operation_id}/undo")
async def undo(
    board_id: str,
    operation_id: str,
    request: Request,
    author: Actor,
    content_type: JsonOnly,
):
    payload = await _mutation_payload(request, Undo)
    await _agent_presence(board_id, payload.presence_id, author)
    return await _accepted(board_id, collaboration.undo, author, operation_id)


@board.get("/history", dependencies=[Depends(_single_query)])
def history(
    board_id: str,
    limit: Limit = 50,
    before: int | None = Query(default=None, ge=1, le=MAX_INTEGER),
):
    return collaboration.history(board_id, limit, before)


@board.get("/render.png", dependencies=[Depends(_single_query)])
def render(board_id: str, query: Annotated[RenderQuery, Query()]):
    revision = query.revision
    elements = collaboration.render_source(board_id, revision)
    png, _ = render_png(elements)
    return Response(
        png,
        media_type="image/png",
        headers={
            "ETag": f'"board-revision-{revision}-png-v1"',
            "X-Content-Type-Options": "nosniff",
        },
    )


def _gate(board_id: str) -> None:
    with storage._transaction() as db:
        storage._board(db, board_id)


async def _require_presence(board_id, identifier, author):
    # Trash drops a board's presence; name the trashed board, not the lost presence.
    await to_thread(_gate, board_id)
    app.state.presence.require(board_id, identifier, author)


async def _agent_presence(board_id, identifier, author):
    if author.kind == "agent":
        await _require_presence(board_id, identifier, author)


async def _metadata(board_id, request):
    payload = await _mutation_payload(request, PresenceMetadata)
    metadata = payload.model_dump()
    cursor = await to_thread(
        collaboration.presence_context, board_id, metadata["focus"], metadata["target"]
    )
    return metadata, cursor


@board.post("/presence", status_code=201)
async def create_presence(
    board_id: str, request: Request, author: Actor, content_type: JsonOnly
):
    metadata, cursor = await _metadata(board_id, request)
    presence = app.state.presence.create(board_id, author, metadata)
    return {
        "presence_id": presence["presence_id"],
        "cursor": cursor,
        "presence": presence,
    }


@board.patch("/presence/{presence_id}")
async def update_presence(
    board_id: str,
    presence_id: str,
    request: Request,
    author: Actor,
    content_type: JsonOnly,
):
    await _require_presence(board_id, presence_id, author)
    metadata, _ = await _metadata(board_id, request)
    return app.state.presence.update(board_id, presence_id, author, metadata)


@board.delete("/presence/{presence_id}")
async def done(board_id: str, presence_id: str, author: Actor):
    return app.state.presence.done(board_id, presence_id, author)


def _after(request):
    values = request.query_params.getlist("after")
    if len(values) == 1 and re.fullmatch(r"[0-9]+", values[0]):
        digits = values[0].lstrip("0") or "0"
        if len(digits) <= MAX_INTEGER_DIGITS and int(digits) <= MAX_INTEGER:
            return int(digits)
    raise BoardError(
        400,
        "bad_cursor",
        "watch after must be one non-negative decimal SQLite integer.",
    )


@board.get("/watch")
async def watch(board_id: str, request: Request, author: Actor):
    after = _after(request)
    _single_query(request)
    identifier = request.query_params.get("presence_id")
    await _require_presence(board_id, identifier, author)
    current, title = await to_thread(collaboration.watch_cursor, board_id, after)
    return app.state.notifier.connect(
        board_id, identifier, author, after, current, title
    )


api.include_router(board)
app.include_router(api)
