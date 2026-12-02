from asyncio import to_thread
from concurrent.futures import Future
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event, Thread

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import JSONResponse, StreamingResponse
from nm_core.config import load_env
from nm_core.logging import configure_logging
from nm_core.manifest import load_manifest
from nm_core.scheduler import run_scheduler
from nm_core.web import install_guard

from . import detail, image, linear, store
from .model import KINDS

KNOWN_KINDS = frozenset(kind for kinds in KINDS.values() for kind in kinds)

repo = Path(__file__).resolve().parents[4]
load_env(repo)
manifest = load_manifest(repo / "services" / "activity" / "service.toml")


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging(manifest.name)
    await to_thread(store.initialize)
    stop = Event()
    ready: Future[None] = Future()
    scheduler = Thread(
        target=run_scheduler,
        args=(manifest, stop),
        kwargs={"ready": ready},
        daemon=True,
    )
    scheduler.start()
    try:
        await to_thread(ready.result, timeout=10)
    except BaseException:
        # Startup timed out or failed; do not wait for a stuck scheduler.
        stop.set()
        raise
    try:
        yield
    finally:
        stop.set()
        await to_thread(scheduler.join)


app = FastAPI(lifespan=lifespan, openapi_url=None)
install_guard(app)


@app.get(f"{manifest.route}/api/events")
def events(
    response: Response,
    source: str | None = None,
    kind: str | None = None,
    q: str | None = None,
    before: str | None = Query(None, pattern=r"^[1-9][0-9]{0,18}$"),
    limit: int = Query(50, ge=1, le=200),
):
    event_id = int(before) if before is not None else None
    if event_id is not None and event_id > 2**63 - 1:
        raise HTTPException(422, "invalid activity cursor")
    kinds = {value.strip() for value in kind.split(",")} if kind else set()
    if not kinds <= KNOWN_KINDS:
        raise HTTPException(400, "unknown activity kind")
    response.headers["Cache-Control"] = "no-store"
    return store.list_events(
        source=source, kinds=kinds, q=q, before=event_id, limit=limit
    )


def _stored_event(id: str) -> dict | None:
    event_id = int(id) if len(id) <= 19 and id.isascii() and id.isdecimal() else 0
    return store.get_event(event_id) if 0 < event_id < 2**63 else None


@app.get(f"{manifest.route}/api/events/{{id}}/detail")
def event_detail(id: str):
    event = _stored_event(id)
    if event is None:
        status, payload = (
            404,
            {"event": None, "detail": None, "error": "Activity event not found"},
        )
    else:
        status, payload = detail.resolve(event, repo)
    return JSONResponse(
        payload, status_code=status, headers={"Cache-Control": "no-store"}
    )


@app.get(f"{manifest.route}/api/events/{{id}}/image")
def event_image(id: str, url: str = Query(max_length=4096)):
    try:
        event = _stored_event(id)
        if event is None:
            raise image.ImageError(404, "Activity event not found")
        content_type, length, chunks = image.fetch(event, url, repo)
    except image.ImageError as exc:
        return JSONResponse(
            {"error": exc.message},
            status_code=exc.status,
            headers={"Cache-Control": "no-store"},
        )
    headers = {
        "Cache-Control": "private, max-age=3600",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'",
    }
    if length is not None:
        headers["Content-Length"] = str(length)
    return StreamingResponse(chunks, media_type=content_type, headers=headers)


@app.get(f"{manifest.route}/api/sources")
def sources(response: Response):
    response.headers["Cache-Control"] = "no-store"
    report = store.list_sources()
    if not linear.is_configured():
        for source in report["sources"]:
            if source["name"] == "linear":
                source.update(status="not_configured", error=None)
    return report


@app.get(f"{manifest.route}/healthz")
def healthz():
    return {"status": "ok"}
