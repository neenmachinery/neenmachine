"""The guarded read-only v1 JSON interface for the agent timeline service."""

import logging
from asyncio import to_thread
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from nm_core.manifest import load_manifest
from nm_core.scheduler import scheduled
from nm_core.web import install_guard

from . import storage
from .model import (
    DEFAULT_POST_LIMIT,
    MAX_POST_LIMIT,
    HealthResponse,
    PostDetailResponse,
    PostPageResponse,
    ProfileListResponse,
    ProfileResponse,
    SchemaError,
    TimelineError,
)

logger = logging.getLogger("nm_core.timeline")
manifest = load_manifest(Path(__file__).resolve().parents[2] / "service.toml")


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


@app.exception_handler(RequestValidationError)
async def request_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    details = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"] if part != "body")
        details.append(f"{location}: {error['msg']}" if location else error["msg"])
    return JSONResponse(
        {
            "code": "invalid_request",
            "detail": "; ".join(details) or "request parameters are invalid.",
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


@app.get(f"{manifest.route}/healthz", response_model=HealthResponse)
def healthz() -> HealthResponse:
    return HealthResponse(status="ok")


@api.get("/profiles", response_model=ProfileListResponse)
def list_profiles() -> ProfileListResponse:
    return storage.list_profiles()


@api.get("/profiles/{handle}", response_model=ProfileResponse)
def get_profile(handle: str) -> ProfileResponse:
    return storage.get_profile(handle)


@api.get("/posts", response_model=PostPageResponse)
def list_posts(
    before: str | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_POST_LIMIT)] = DEFAULT_POST_LIMIT,
    profile: str | None = None,
) -> PostPageResponse:
    return storage.list_posts(before=before, limit=limit, profile=profile)


@api.get("/posts/{post_id}", response_model=PostDetailResponse)
def get_post(post_id: str) -> PostDetailResponse:
    return storage.get_post(post_id)


app.include_router(api)
