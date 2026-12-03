"""Guarded JSON board interface and bounded PNG delivery."""

import json
import logging
import math
from asyncio import to_thread
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from nm_core.logging import configure_logging
from nm_core.web import install_guard
from pydantic import BaseModel, ValidationError

from . import storage
from .model import (
    MAX_INTEGER,
    ApplyStructure,
    Author,
    BoardCreate,
    BoardError,
    FinishTurn,
    HumanSave,
    VersionRequest,
)
from .render import font_manifest, render_png
from .scene import MAX_SCENE_BYTES
from .stream import EventStream, Notifier

logger = logging.getLogger("nm_core.board")
MAX_INTEGER_DIGITS = len(str(MAX_INTEGER))


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging("board")
    await to_thread(font_manifest)
    await to_thread(storage.initialize)
    app.state.notifier = Notifier()
    try:
        yield
    finally:
        app.state.notifier.close()


app = FastAPI(lifespan=lifespan, openapi_url=None, redirect_slashes=False)
install_guard(app)
api = APIRouter(prefix="/board/api")


@app.middleware("http")
async def no_store(request: Request, call_next):
    response = await call_next(request)
    if (
        request.method == "PUT"
        and request.url.path.startswith("/board/api/boards/")
        and request.url.path.endswith(("/human", "/structure"))
        and response.status_code == 413
    ):
        body = b"".join([chunk async for chunk in response.body_iterator])
        if body in {b"Content Too Large", b'{"detail":"Content Too Large"}'}:
            response = JSONResponse(
                {
                    "code": "board_too_large",
                    "detail": (
                        "human request exceeds the 2 MiB limit."
                        if request.url.path.endswith("/human")
                        else "semantic request exceeds the 2 MiB limit."
                    ),
                },
                status_code=413,
            )
        else:
            response = Response(body, status_code=413, headers=dict(response.headers))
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
    return "; ".join(details)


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
    try:
        parsed = json.loads(
            await request.body(),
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
            f"request body contains duplicate key {exc.args[0]}.",
        ) from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BoardError(
            422, "invalid_request", "request body must be valid JSON."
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
Version = Annotated[int, Query(ge=1, le=MAX_INTEGER)]


@app.get("/board/healthz")
def healthz():
    return {"status": "ok"}


@api.get("/boards")
def boards(limit: Limit = 50, offset: Offset = 0):
    return storage.list_boards(limit, offset)


@api.post("/boards", status_code=201)
async def create_board(request: Request, author: Actor, content_type: JsonOnly):
    payload = await _mutation_payload(request, BoardCreate)
    return await app.state.notifier.write(storage.create_board, payload.title, author)


@api.get("/boards/{board_id}/document")
def document(board_id: str):
    return storage.get_document(board_id)


@api.put("/boards/{board_id}/human", max_body_size=MAX_SCENE_BYTES)
async def save_human(
    board_id: str, request: Request, author: Actor, content_type: JsonOnly
):
    payload = await _mutation_payload(request, HumanSave)
    return await app.state.notifier.write(
        storage.save_human, board_id, payload.version, payload.elements, author
    )


@api.get("/boards/{board_id}/read")
def read_board(board_id: str):
    return storage.read_board(board_id)


@api.post("/boards/{board_id}/handoff")
async def handoff(
    board_id: str, request: Request, author: Actor, content_type: JsonOnly
):
    payload = await _mutation_payload(request, VersionRequest)
    return await app.state.notifier.write(
        storage.handoff, board_id, payload.version, author
    )


@api.post("/boards/{board_id}/turns/{turn_id}/claim")
async def claim(
    board_id: str, turn_id: str, request: Request, author: Actor, content_type: JsonOnly
):
    payload = await _mutation_payload(request, VersionRequest)
    return await app.state.notifier.write(
        storage.claim, board_id, turn_id, payload.version, author
    )


@api.put("/boards/{board_id}/structure", max_body_size=MAX_SCENE_BYTES)
async def apply_structure(
    board_id: str, request: Request, author: Actor, content_type: JsonOnly
):
    payload = await _mutation_payload(request, ApplyStructure)
    return await app.state.notifier.write(
        storage.apply_structure,
        board_id,
        payload.version,
        payload.turn_id,
        payload.structure_text,
        payload.summary,
        author,
    )


@api.post("/boards/{board_id}/turns/{turn_id}/finish")
async def finish(
    board_id: str, turn_id: str, request: Request, author: Actor, content_type: JsonOnly
):
    payload = await _mutation_payload(request, FinishTurn)
    return await app.state.notifier.write(
        storage.finish, board_id, turn_id, payload.version, payload.summary, author
    )


@api.post("/boards/{board_id}/turns/{turn_id}/take-back")
async def take_back(
    board_id: str, turn_id: str, request: Request, author: Actor, content_type: JsonOnly
):
    payload = await _mutation_payload(request, VersionRequest)
    return await app.state.notifier.write(
        storage.take_back, board_id, turn_id, payload.version, author
    )


@api.post("/boards/{board_id}/turns/{turn_id}/undo")
async def undo(
    board_id: str, turn_id: str, request: Request, author: Actor, content_type: JsonOnly
):
    payload = await _mutation_payload(request, VersionRequest)
    return await app.state.notifier.write(
        storage.undo, board_id, turn_id, payload.version, author
    )


def _stream_cursor(request: Request) -> int:
    values = request.query_params.getlist("after")
    if (
        len(values) != 1
        or not values[0]
        or not values[0].isascii()
        or not values[0].isdigit()
        or len(values[0]) > MAX_INTEGER_DIGITS
    ):
        raise BoardError(
            400,
            "bad_cursor",
            "stream after must be one non-negative decimal SQLite integer.",
        )
    after = int(values[0])
    if after > MAX_INTEGER:
        raise BoardError(
            400,
            "bad_cursor",
            "stream after must be one non-negative decimal SQLite integer.",
        )
    return after


@api.get("/stream")
async def stream(request: Request, board_id: str = Query(min_length=1)):
    after = _stream_cursor(request)
    initial = await to_thread(storage.stream_batch, board_id, after)
    return EventStream(
        app.state.notifier.events(board_id, after, initial),
        media_type="text/event-stream",
    )


@api.get("/boards/{board_id}/history")
def history(
    board_id: str,
    limit: Limit = 50,
    before: int | None = Query(default=None, ge=1, le=MAX_INTEGER),
):
    return storage.history(board_id, limit, before)


@api.get("/boards/{board_id}/render.png")
def render(board_id: str, version: Version):
    elements = storage.render_source(board_id, version)
    png, _ = render_png(elements)
    return Response(
        png,
        media_type="image/png",
        headers={
            "ETag": f'"board-{version}-png-v1"',
            "X-Content-Type-Options": "nosniff",
        },
    )


app.include_router(api)
