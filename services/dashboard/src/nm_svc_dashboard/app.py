"""Report service health and schedules as JSON."""

import asyncio
import http.client
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime

from fastapi import FastAPI
from nm_core.config import data_dir, load_env
from nm_core.cron import parse_cron
from nm_core.manifest import LOOPBACK, Manifest, ManifestError, discover
from nm_core.trust import RequestGuard
from nm_core.web import REPO_ROOT, REVISION

PROBE_TIMEOUT = 1.0

app = FastAPI(title="dashboard", docs_url=None, redoc_url=None, openapi_url=None)
load_env(REPO_ROOT)
app.add_middleware(RequestGuard, origin_exempt_paths=frozenset())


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
    return {**await collect(), "revision": REVISION}
