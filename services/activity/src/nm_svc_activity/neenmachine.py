import http.client
import json
import os
import shutil
from contextlib import closing
from datetime import UTC, datetime

from nm_core.config import data_dir
from nm_core.manifest import LOOPBACK

from .model import Event, utc_timestamp


def _dashboard() -> dict:
    with closing(http.client.HTTPConnection(LOOPBACK, 8100, timeout=5)) as conn:
        conn.request("GET", "/api/services")
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError("dashboard is unavailable")
        return json.load(response)


def _diff(
    dashboard: dict, free_pct: float, threshold: float, cursor: str | None, now: str
) -> tuple[list[Event], str]:
    if dashboard.get("error") or not isinstance(dashboard["services"], list):
        raise ValueError("dashboard status is unavailable")
    previous = json.loads(cursor) if cursor else None
    events: list[Event] = []

    def emit(
        kind: str, title: str, scope: str | None, identity: tuple, at: str = now
    ) -> None:
        external_id = json.dumps((kind, *identity), separators=(",", ":"))
        events.append(
            Event("neenmachine", kind, title, "/", scope, None, at, external_id, {})
        )

    revision = dashboard["revision"]
    if not isinstance(revision, str) or not revision:
        raise ValueError("invalid dashboard revision")
    if revision == "unknown":
        revision = previous["revision"] if previous else None
    old_revision = previous["revision"] if previous else None
    if old_revision and revision != old_revision:
        emit("deploy", f"deployed neenmachine at {revision}", "dashboard", (now,))

    services, runs = {}, {}
    for service in dashboard["services"]:
        name, health = service["name"], service["health"]["state"]
        if not isinstance(name, str) or health not in ("up", "down"):
            raise ValueError("invalid dashboard service health")
        services[name] = health
        old_health = previous["services"].get(name) if previous else None
        if old_health and health != old_health:
            emit(
                f"service_{health}",
                f"{name} went down" if health == "down" else f"{name} came back up",
                name,
                (name, now),
            )

        old_runs = previous["runs"].get(name, {}) if previous else {}
        runs[name] = last_runs = {}
        for job in service["schedule"]:
            job_name, status, last_run = job["name"], job["status"], job["last_run_at"]
            if status == "unreadable":
                if job_name in old_runs:
                    last_runs[job_name] = old_runs[job_name]
                continue
            if status not in (None, "ok", "error"):
                raise ValueError("invalid dashboard schedule status")
            at = (
                utc_timestamp(datetime.fromisoformat(last_run))
                if last_run is not None
                else None
            )
            last_runs[job_name] = [status, at]
            if (
                previous
                and status == "error"
                and at
                and old_runs.get(job_name) != [status, at]
            ):
                emit(
                    "run_failed",
                    f"{name} job {job_name} failed",
                    name,
                    (name, job_name, at),
                    at,
                )

    disk_low = free_pct < threshold
    if previous and disk_low and not previous["disk_low"]:
        emit("disk_low", f"data volume has {free_pct:.1f}% free space", None, (now,))
    return events, json.dumps(
        {
            "revision": revision,
            "services": services,
            "runs": runs,
            "disk_low": disk_low,
        },
        separators=(",", ":"),
    )


def poll(cursor: str | None) -> tuple[list[Event], str | None]:
    threshold = float(os.environ.get("NM_ACTIVITY_DISK_LOW_PERCENT", "10"))
    if not 0 <= threshold <= 100:
        raise ValueError("invalid disk threshold")
    usage = shutil.disk_usage(data_dir())
    return _diff(
        _dashboard(),
        usage.free / usage.total * 100,
        threshold,
        cursor,
        utc_timestamp(datetime.now(UTC)),
    )
