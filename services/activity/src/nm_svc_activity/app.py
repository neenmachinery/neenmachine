from asyncio import to_thread
from concurrent.futures import Future
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event, Thread

from fastapi import FastAPI
from nm_core.config import load_env
from nm_core.manifest import load_manifest
from nm_core.scheduler import run_scheduler
from nm_core.web import install_guard

repo = Path(__file__).resolve().parents[4]
load_env(repo)
manifest = load_manifest(repo / "services" / "activity" / "service.toml")


@asynccontextmanager
async def lifespan(app: FastAPI):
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


@app.get(f"{manifest.route}/api/hello")
def hello():
    return {"message": "hello from activity"}


@app.get(f"{manifest.route}/healthz")
def healthz():
    return {"status": "ok"}
