"""FastAPI entrypoint for the encrypted documents vault service."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from nm_core.manifest import load_manifest
from nm_core.scheduler import scheduled
from nm_core.web import install_guard

from .keychain import default_key_adapter
from .keys import KeyAdapter
from .store import DocumentStore

manifest = load_manifest(Path(__file__).resolve().parents[2] / "service.toml")


def create_app(
    *,
    key_adapter: KeyAdapter | None = None,
    db_path: Path | None = None,
) -> FastAPI:
    adapter = key_adapter if key_adapter is not None else default_key_adapter()
    store = DocumentStore(key_adapter=adapter, db_path=db_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await asyncio.to_thread(store.initialize)
        app.state.store = store
        async with scheduled(manifest):
            yield

    application = FastAPI(
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    install_guard(application, manifest.name)

    @application.middleware("http")
    async def no_store(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @application.get(f"{manifest.route}/healthz")
    async def healthz() -> dict[str, str]:
        return await asyncio.to_thread(store.health)

    return application


app = create_app()
