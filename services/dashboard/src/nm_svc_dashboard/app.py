"""The dashboard: one page with the health and schedules of every service."""

import asyncio
import hashlib
import http.client
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles
from nm_core.config import data_dir
from nm_core.cron import parse_cron
from nm_core.manifest import LOOPBACK, Manifest, ManifestError, discover
from nm_core.web import mount_ui

# The workspace installs this package editable, so the source tree locates the repo.
REPO_ROOT = Path(__file__).resolve().parents[4]
PROBE_TIMEOUT = 1.0
REFRESH_SECONDS = 30

app = FastAPI(title="dashboard", docs_url=None, redoc_url=None, openapi_url=None)
templates = mount_ui(app, "/", Path(__file__).parent / "templates")

# The installable app shell: manifest and icons under /pwa, the worker at /sw.js.
PWA_DIR = Path(__file__).with_name("pwa")
app.mount("/pwa", StaticFiles(directory=PWA_DIR), name="pwa")
_shell_hash = hashlib.sha256(
    b"".join(path.read_bytes() for path in sorted(PWA_DIR.iterdir()))
    + files("nm_core").joinpath("static", "base.css").read_bytes()
).hexdigest()[:12]
SERVICE_WORKER = (
    Path(__file__).with_name("sw.js").read_text().replace("__VERSION__", _shell_hash)
)


@app.get("/sw.js", include_in_schema=False)
def service_worker() -> Response:
    return Response(
        SERVICE_WORKER,
        media_type="text/javascript",
        headers={"Cache-Control": "no-cache"},
    )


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


def relative(iso: str, now: str) -> str:
    """Render the time from now to iso as 'in 2h 5m' or '3m ago'."""
    seconds = round(
        (datetime.fromisoformat(iso) - datetime.fromisoformat(now)).total_seconds()
    )
    minutes = abs(seconds) // 60
    if minutes < 1:
        return "just now"
    days, hours, minutes = minutes // 1440, minutes // 60 % 24, minutes % 60
    if days:
        text = f"{days}d {hours}h" if hours else f"{days}d"
    elif hours:
        text = f"{hours}h {minutes}m" if minutes else f"{hours}h"
    else:
        text = f"{minutes}m"
    return f"in {text}" if seconds > 0 else f"{text} ago"


def local_time(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone().strftime("%a %d %b %H:%M")


templates.env.globals.update(relative=relative, local_time=local_time)


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


@app.get("/api/services")
async def api_services() -> dict:
    return await collect()


@app.get("/", include_in_schema=False)
async def index(request: Request):
    data = await collect()
    up = sum(service["health"]["state"] == "up" for service in data["services"])
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {**data, "up": up},
        headers={"Refresh": str(REFRESH_SECONDS)},
    )
