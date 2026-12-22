"""Report service health and schedules as JSON."""

import asyncio
import http.client
import json
import logging
import os
import shutil
import sqlite3
import time
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Thread

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from nm_core.backup import backup_is_stale, create_backup
from nm_core.config import data_dir
from nm_core.cron import parse_cron
from nm_core.errors import SafeError
from nm_core.manifest import LOOPBACK, Manifest, ManifestError, discover, load_manifest
from nm_core.scheduler import scheduled
from nm_core.web import REPO_ROOT, REVISION, install_guard

from . import checks, machine_health

_LOG = logging.getLogger("nm_core.dashboard")
PROBE_TIMEOUT = 1.0
STARTUP_BACKUP_MAX_AGE = timedelta(hours=24)


def nightly_backup() -> None:
    create_backup(discover(REPO_ROOT))


def catch_up_backup() -> bool:
    """Run at most one catch-up backup on startup if the newest set is over 24 h old.

    Destination or backup failures are logged and swallowed so dashboard and its
    scheduler still start without retrying or spinning.
    """
    try:
        stale = backup_is_stale(
            data_dir(),
            os.environ.get("NM_BACKUP_DIR"),
            STARTUP_BACKUP_MAX_AGE,
        )
    except (OSError, ValueError) as exc:
        detail = exc.strerror if isinstance(exc, OSError) else str(exc)
        _LOG.warning("skipping startup backup check: %s", detail)
        return False
    if not stale:
        return False
    try:
        nightly_backup()
    except Exception as exc:  # noqa: BLE001 - backup failure must not block startup
        detail = (
            str(exc)
            if isinstance(exc, SafeError)
            else exc.strerror
            if isinstance(exc, OSError)
            else type(exc).__name__
        )
        _LOG.error("startup catch-up backup failed: %s", detail)
        return False
    return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    manifest = load_manifest(Path(__file__).resolve().parents[2] / "service.toml")
    await asyncio.to_thread(machine_health.initialize)
    await asyncio.to_thread(checks.initialize)
    Thread(
        target=catch_up_backup,
        name="dashboard-startup-backup",
        daemon=True,
    ).start()
    async with scheduled(manifest):
        yield


app = FastAPI(
    lifespan=lifespan,
    title="dashboard",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
install_guard(app, "dashboard")


def probe(port: int, path: str, timeout: float = PROBE_TIMEOUT) -> dict:
    """GET http://127.0.0.1:<port><path>; up only on HTTP 200 within the timeout."""
    start = time.perf_counter()
    connection = http.client.HTTPConnection(LOOPBACK, port, timeout=timeout)
    try:
        connection.request("GET", path)
        status = connection.getresponse().status
    except TimeoutError:
        return {"state": "down", "latency_ms": None, "detail": "timed out"}
    except OSError, http.client.HTTPException:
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


@app.get("/api/checks")
async def api_checks() -> dict:
    """The newest doctor result (check names only) and newest complete backup time."""
    return {
        "doctor": await asyncio.to_thread(checks.doctor),
        "backup": {"newest_at": await asyncio.to_thread(checks.newest_backup)},
    }


@app.middleware("http")
async def machine_no_store(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path == "/api/machines" or path.startswith("/api/machines/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def _unique_keys(pairs: list[tuple[str, object]]) -> dict:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return value


async def _machine_json(request: Request, invalid: str) -> object:
    limit = 32 * 1024
    size = request.headers.get("content-length", "").lstrip("0")
    if size.isascii() and size.isdecimal() and (len(size) > 5 or int(size) > limit):
        raise HTTPException(413, "report_too_large")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413, "report_too_large")
        body.extend(chunk)
    try:
        return json.loads(body.decode("utf-8"), object_pairs_hook=_unique_keys)
    except ValueError, RecursionError:
        raise HTTPException(400, invalid) from None


@app.post("/api/machines/reports")
async def post_machine_report(request: Request) -> JSONResponse:
    report = await _machine_json(request, "invalid_report")
    try:
        added = await asyncio.to_thread(
            machine_health.record, report, datetime.now(UTC)
        )
    except machine_health.InvalidReport:
        raise HTTPException(400, "invalid_report") from None
    except machine_health.MachineRetired:
        raise HTTPException(409, "machine_retired") from None
    except machine_health.UnsupportedVersion:
        raise HTTPException(422, "unsupported_version") from None
    return JSONResponse({"ok": True}, status_code=201 if added else 200)


@app.get("/api/machines")
def get_machines(include_retired: str = "0") -> dict:
    if include_retired not in ("0", "1"):
        raise HTTPException(400, "invalid_include_retired")
    return {
        "machines": machine_health.list_machines(
            datetime.now(UTC), include_retired == "1"
        )
    }


@app.patch("/api/machines/{machine_id}")
async def patch_machine(machine_id: str, request: Request) -> dict:
    body = await _machine_json(request, "invalid_patch")
    if (
        type(body) is not dict
        or body.keys() != {"retired"}
        or type(body["retired"]) is not bool
    ):
        raise HTTPException(400, "invalid_patch")
    updated = await asyncio.to_thread(
        machine_health.set_retired, machine_id, body["retired"], datetime.now(UTC)
    )
    if not updated:
        raise HTTPException(404, "machine_not_found")
    return {"ok": True}
