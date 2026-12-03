"""Report service health and schedules as JSON."""

import asyncio
import http.client
import os
import shutil
import sqlite3
import time
from concurrent.futures import Future
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Thread

from fastapi import FastAPI
from nm_core.backup import create_backup
from nm_core.config import data_dir
from nm_core.cron import parse_cron
from nm_core.logging import configure_logging
from nm_core.manifest import LOOPBACK, Manifest, ManifestError, discover, load_manifest
from nm_core.scheduler import run_scheduler
from nm_core.web import REPO_ROOT, REVISION, install_guard

PROBE_TIMEOUT = 1.0


def nightly_backup() -> None:
    create_backup(discover(REPO_ROOT))


@asynccontextmanager
async def lifespan(app: FastAPI):
    manifest = load_manifest(REPO_ROOT / "services" / "dashboard" / "service.toml")
    configure_logging(manifest.name)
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
        await asyncio.to_thread(ready.result, timeout=10)
    except BaseException:
        stop.set()
        raise
    try:
        yield
    finally:
        stop.set()
        await asyncio.to_thread(scheduler.join)


app = FastAPI(
    lifespan=lifespan,
    title="dashboard",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
install_guard(app)


def probe(port: int, path: str, timeout: float = PROBE_TIMEOUT) -> dict:
    """GET http://127.0.0.1:<port><path>; up only on HTTP 200 within the timeout."""
    start = time.perf_counter()
    connection = http.client.HTTPConnection(LOOPBACK, port, timeout=timeout)
    try:
        connection.request("GET", path)
        status = connection.getresponse().status
    except TimeoutError:
        return {"state": "down", "latency_ms": None, "detail": "timed out"}
    except (OSError, http.client.HTTPException):
        return {"state": "down", "latency_ms": None, "detail": "not reachable"}
    finally:
        connection.close()
    if status != 200:
        return {"state": "down", "latency_ms": None, "detail": f"HTTP {status}"}
    latency = round((time.perf_counter() - start) * 1000)
    return {"state": "up", "latency_ms": latency, "detail": None}


def last_runs(service: str) -> dict[str, tuple[str, str]] | None:
    """Read {job: (last_run_at, status)} without writing; None if the DB is unreadable.

    A missing DB or schedule_runs table means no job has run yet.
    """
    path = data_dir() / service / f"{service}.db"
    if not path.exists():
        return {}
    uri = f"{path.resolve().as_uri()}?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as db:
            rows = db.execute(
                "SELECT name, last_run_at, status FROM schedule_runs"
            ).fetchall()
    except sqlite3.OperationalError as exc:
        return {} if str(exc).startswith("no such table") else None
    except sqlite3.Error:
        return None
    return {name: (last_run_at, status) for name, last_run_at, status in rows}


def service_status(manifest: Manifest, now: datetime) -> dict:
    health_path = "/healthz" if manifest.route == "/" else f"{manifest.route}/healthz"
    runs = last_runs(manifest.name) if manifest.schedule else {}
    jobs = []
    for job in manifest.schedule:
        if runs is None:
            last_run_at, status = None, "unreadable"
        else:
            last_run_at, status = runs.get(job.name, (None, None))
        jobs.append(
            {
                "name": job.name,
                "cron": job.cron,
                "last_run_at": last_run_at,
                "status": status,
                "next_run_at": parse_cron(job.cron).next_run(now).isoformat(),
            }
        )
    return {
        "name": manifest.name,
        "route": manifest.route,
        "health": probe(manifest.port, health_path),
        "schedule": jobs,
    }


def disk(path: Path) -> tuple[int, dict] | None:
    """(device, {total, free} bytes) from filesystem metadata; None if missing or unreadable.

    A missing root is unknown rather than its parent, which may be the boot disk
    while an external drive is unmounted.
    """
    try:
        device = os.stat(path).st_dev
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return device, {"total": usage.total, "free": usage.free}


def storage() -> dict:
    """Free space for the data and artifacts roots, without their paths."""
    # Same default as the artifacts service.
    blobs = os.getenv("NM_ARTIFACTS_DIR") or data_dir() / "artifacts" / "blobs"
    data, artifacts = disk(data_dir()), disk(Path(blobs).expanduser())
    return {
        "data": data and data[1],
        "artifacts": artifacts and artifacts[1],
        "shared": data[0] == artifacts[0] if data and artifacts else None,
    }


async def collect() -> dict:
    now = datetime.now(UTC)
    try:
        manifests = discover(REPO_ROOT)
    except ManifestError as exc:
        return {"checked_at": now.isoformat(), "error": str(exc), "services": []}
    services = await asyncio.gather(
        *(asyncio.to_thread(service_status, m, now) for m in manifests)
    )
    return {"checked_at": now.isoformat(), "error": None, "services": services}


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


@app.get("/api/services")
async def api_services() -> dict:
    return {
        **await collect(),
        "storage": await asyncio.to_thread(storage),
        "revision": REVISION,
    }
