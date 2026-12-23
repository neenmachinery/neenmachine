"""The guarded v1 JSON interface for the agent timeline service."""

import logging
from asyncio import to_thread
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from nm_core.manifest import load_manifest
from nm_core.scheduler import scheduled
from nm_core.web import install_guard, request_author
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import storage
from .model import (
    DEFAULT_EVENT_LIMIT,
    DEFAULT_POST_LIMIT,
    MAX_POST_LIMIT,
    ActivityEventPageResponse,
    Author,
    HealthResponse,
    PostCreateRequest,
    PostDetailResponse,
    PostPageResponse,
    PostResponse,
    ProfileListResponse,
    ProfileResponse,
    ProfileUpsertRequest,
    SchemaError,
    TimelineError,
    parse_event_cursor,
    parse_event_limit,
)

logger = logging.getLogger("nm_core.timeline")
manifest = load_manifest(Path(__file__).resolve().parents[2] / "service.toml")

_SAFE_ERROR_FIELDS = frozenset(
    {
        "after",
        "before",
        "limit",
        "profile",
        "handle",
        "post_id",
        "display_name",
        "bio",
        "avatar_artifact_id",
        "expected_version",
        "body",
        "links",
        "media",
        "artifact_id",
        "alt",
        "reply_to",
        "idempotency_key",
    }
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        await to_thread(storage.initialize)
    except SchemaError:
        raise
    except Exception:  # noqa: BLE001 - ASGI logs startup exceptions, including their causes.
        raise SchemaError("timeline schema initialization failed.") from None
    logger.info("timeline startup ready: schema=v1 integrity=ok foreign_keys=ok")
    async with scheduled(manifest):
        yield


app = FastAPI(lifespan=lifespan, openapi_url=None, redirect_slashes=False)
install_guard(app, manifest.name)
api = APIRouter(prefix=f"{manifest.route}/api")


@app.middleware("http")
async def no_store(request: Request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(TimelineError)
async def timeline_error(request: Request, exc: TimelineError) -> JSONResponse:
    return JSONResponse(
        exc.body,
        status_code=exc.status,
        headers={"Cache-Control": "no-store"},
    )


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    if exc.status_code == 400:
        return JSONResponse(
            {
                "code": "invalid_request",
                "detail": "request body must be valid UTF-8 JSON.",
            },
            status_code=400,
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        {"detail": exc.detail},
        status_code=exc.status_code,
        headers={"Cache-Control": "no-store"},
    )


@app.exception_handler(RequestValidationError)
async def request_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    details: list[str] = []
    for error in exc.errors():
        err_type = error.get("type", "")
        if err_type == "extra_forbidden":
            details.append("unknown field is not permitted")
            continue
        if err_type == "json_invalid":
            details.append("request body must be valid JSON")
            continue
        if err_type in {"model_type", "dict_type"}:
            details.append("request body must be a JSON object")
            continue
        raw_loc = error.get("loc", ())
        if raw_loc and raw_loc[0] in {"body", "query", "path"}:
            raw_loc = raw_loc[1:]
        loc_parts = [
            str(part)
            for part in raw_loc
            if isinstance(part, int) or part in _SAFE_ERROR_FIELDS
        ]
        location = ".".join(loc_parts)
        msg = str(error.get("msg", "invalid value")).removeprefix("Value error, ")
        if not msg.isprintable() or len(msg) > 160:
            msg = "invalid value"
        details.append(f"{location}: {msg}" if location else msg)
    return JSONResponse(
        {
            "code": "invalid_request",
            "detail": "; ".join(dict.fromkeys(details))
            or "request parameters are invalid.",
        },
        status_code=422,
        headers={"Cache-Control": "no-store"},
    )


@app.exception_handler(Exception)
async def unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    logger.error(
        "unexpected timeline request failure: error=%s",
        type(exc).__name__,
    )
    return JSONResponse(
        {
            "code": "internal_error",
            "detail": "timeline could not complete the request.",
        },
        status_code=500,
        headers={"Cache-Control": "no-store"},
    )


def _author(request: Request) -> Author:
    try:
        claim, login = request_author(request)
    except ValueError as exc:
        raise TimelineError(422, "invalid_request", str(exc)) from None
    clean_login = login.strip() or None if login is not None else None
    return Author(claim or clean_login or "local", clean_login)


Actor = Annotated[Author, Depends(_author)]


@app.get(f"{manifest.route}/healthz", response_model=HealthResponse)
def healthz() -> HealthResponse:
    return HealthResponse(status="ok")


@api.get("/profiles", response_model=ProfileListResponse)
def list_profiles() -> ProfileListResponse:
    return storage.list_profiles()


@api.get("/profiles/{handle}", response_model=ProfileResponse)
def get_profile(handle: str) -> ProfileResponse:
    return storage.get_profile(handle)


@api.put("/profiles/{handle}", response_model=ProfileResponse)
def put_profile(
    handle: str,
    payload: ProfileUpsertRequest,
    author: Actor,
    response: Response,
) -> ProfileResponse:
    profile, created = storage.upsert_profile(handle, payload, author)
    response.status_code = 201 if created else 200
    logger.info(
        "timeline profile write: outcome=%s version=%d",
        "created" if created else "updated",
        profile.version,
    )
    return profile


@api.get("/posts", response_model=PostPageResponse)
def list_posts(
    before: str | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_POST_LIMIT)] = DEFAULT_POST_LIMIT,
    profile: str | None = None,
) -> PostPageResponse:
    return storage.list_posts(before=before, limit=limit, profile=profile)


@api.post("/posts", response_model=PostResponse)
def create_post(
    payload: PostCreateRequest,
    author: Actor,
    response: Response,
) -> PostResponse:
    post, created = storage.create_post(payload, author)
    response.status_code = 201 if created else 200
    logger.info(
        "timeline post %s: post_id=%s links=%d media=%d has_reply=%s",
        "created" if created else "replayed",
        post.id,
        len(post.links),
        len(post.media),
        post.reply_to is not None,
    )
    return post


@api.get("/posts/{post_id}", response_model=PostDetailResponse)
def get_post(post_id: str) -> PostDetailResponse:
    return storage.get_post(post_id)


@api.get("/events", response_model=ActivityEventPageResponse)
def list_events(
    request: Request,
    after: str = "0",
    limit: str = str(DEFAULT_EVENT_LIMIT),
) -> ActivityEventPageResponse:
    if any(
        len(request.query_params.getlist(name)) != 1 for name in request.query_params
    ):
        raise TimelineError(
            422,
            "invalid_request",
            "query parameters must not be repeated.",
        )
    return storage.list_activity_events(
        after=parse_event_cursor(after),
        limit=parse_event_limit(limit),
    )


app.include_router(api)
