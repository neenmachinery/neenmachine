import logging
from asyncio import to_thread
from concurrent.futures import Future
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Thread

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from nm_core.config import load_env
from nm_core.db import connect
from nm_core.logging import configure_logging
from nm_core.manifest import load_manifest
from nm_core.notify import notify
from nm_core.scheduler import run_scheduler
from nm_core.web import mount_ui

repo = Path(__file__).resolve().parents[4]
load_env(repo)
manifest = load_manifest(repo / "services" / "hello" / "service.toml")
logger = logging.getLogger(f"nm_core.{manifest.name}")


def heartbeat() -> None:
    recorded_at = datetime.now(UTC).isoformat(timespec="seconds")
    with closing(connect(manifest.name)) as db, db:
        db.execute("INSERT INTO heartbeats (recorded_at) VALUES (?)", (recorded_at,))
    logger.info("heartbeat recorded at %s", recorded_at)
    notify("hello heartbeat", "heartbeat recorded", level="INFO")


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging(manifest.name)
    with closing(connect(manifest.name)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS heartbeats (recorded_at TEXT NOT NULL)")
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
templates = mount_ui(app, manifest.route, Path(__file__).parent / "templates")


@app.get(manifest.route, response_class=HTMLResponse)
def page(request: Request):
    with closing(connect(manifest.name)) as db:
        last_run = db.execute(
            "SELECT recorded_at FROM heartbeats ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "server_time": datetime.now(UTC).isoformat(timespec="seconds"),
            "last_run": last_run[0] if last_run else None,
        },
    )


@app.get(f"{manifest.route}/healthz")
def healthz():
    return {"status": "ok"}
