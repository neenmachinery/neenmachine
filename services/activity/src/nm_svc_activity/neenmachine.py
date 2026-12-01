import http.client
import json
import logging
import os
import re
import shutil
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from nm_core.config import data_dir
from nm_core.manifest import LOOPBACK, load_manifest

from . import store
from .model import Event, utc_timestamp

_LOG = logging.getLogger(__name__)
_ARTIFACTS_MANIFEST = (
    Path(__file__).resolve().parents[4] / "services/artifacts/service.toml"
)
_ARTIFACT_LIMIT = 50
# Pages back through a burst of uploads; older ones past the bound are skipped.
_ARTIFACT_PAGE, _ARTIFACT_BOUND = 200, 1000
# shortcut: checks only the newest upload events each poll; page through them if
# uploads ever outgrow this.
_PRUNE_LIMIT = 500


def _dashboard() -> dict:
    with closing(http.client.HTTPConnection(LOOPBACK, 8100, timeout=5)) as conn:
        conn.request("GET", "/api/services")
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError("dashboard is unavailable")
        return json.load(response)


def _artifact_events(body: object, route: str) -> list[Event]:
    if not isinstance(body, dict) or not isinstance(body.get("items"), list):
        raise TypeError("invalid artifacts listing")
    events = []
    for item in body["items"]:
        if not isinstance(item, dict):
            continue
        artifact_id, name, created_at = (
            item.get(key) for key in ("id", "name", "created_at")
        )
        if (
            not isinstance(artifact_id, str)
            or not re.fullmatch(r"[0-9a-f]{32}", artifact_id)
            or not isinstance(name, str)
            or not name
            or not isinstance(created_at, str)
        ):
            continue
        try:
            at = utc_timestamp(datetime.fromisoformat(created_at))
            name.encode("utf-8")
        except (ValueError, OverflowError):
            continue
        events.append(
            Event(
                "neenmachine",
                "artifact_uploaded",
                f"uploaded {name}",
                f"{route}/{artifact_id}",
                "artifacts",
                None,
                at,
                f"artifact_uploaded:{artifact_id}",
                {},
            )
        )
    return events


def _poll_artifacts() -> list[Event]:
    seen = set(store.external_ids("neenmachine", "artifact_uploaded", _PRUNE_LIMIT))
    # The first run takes only the newest uploads; it does not backfill history.
    limit = _ARTIFACT_PAGE if seen else _ARTIFACT_LIMIT
    events: list[Event] = []
    try:
        manifest = load_manifest(_ARTIFACTS_MANIFEST)
        with closing(
            http.client.HTTPConnection(LOOPBACK, manifest.port, timeout=5)
        ) as conn:
            for offset in range(0, _ARTIFACT_BOUND, limit):
                conn.request(
                    "GET", f"{manifest.route}/api/files?limit={limit}&offset={offset}"
                )
                response = conn.getresponse()
                if response.status != 200:
                    raise ValueError("artifacts is unavailable")
                body = json.load(response)
                page = _artifact_events(body, manifest.route)
                events += page
                if (
                    not seen
                    or len(body["items"]) < limit
                    or any(event.external_id in seen for event in page)
                ):
                    break
    except (OSError, http.client.HTTPException, TypeError, ValueError):
        # A partial burst would hide its older pages behind the newer ones next poll.
        _LOG.warning("skipping artifacts activity: could not read artifacts listing")
        return []
    return events


def _artifact_gone(conn: http.client.HTTPConnection, route: str, artifact_id: str):
    """True only on the artifacts API's own 404; None when artifacts did not answer."""
    conn.request("GET", f"{route}/api/files/{artifact_id}")
    response = conn.getresponse()
    body = response.read()
    if response.status == 200:
        return False
    if response.status == 404:
        try:
            # Any other 404 (wrong route, another app on the port) proves nothing.
            if json.loads(body) == {"detail": "Artifact not found"}:
                return True
        except ValueError:
            pass
    return None


def _prune_artifacts() -> None:
    """Drop upload events whose file is gone; an artifacts outage keeps them all."""
    prefix, deleted = "artifact_uploaded:", []
    try:
        manifest = load_manifest(_ARTIFACTS_MANIFEST)
        with closing(
            http.client.HTTPConnection(LOOPBACK, manifest.port, timeout=5)
        ) as conn:
            for external_id in store.external_ids(
                "neenmachine", "artifact_uploaded", _PRUNE_LIMIT
            ):
                artifact_id = external_id.removeprefix(prefix)
                if not re.fullmatch(r"[0-9a-f]{32}", artifact_id):
                    continue
                gone = _artifact_gone(conn, manifest.route, artifact_id)
                if gone is None:
                    break
                if gone:
                    deleted.append(external_id)
    except (OSError, http.client.HTTPException, ValueError):
        # Unchecked events wait for the next poll; only proven deletions go.
        _LOG.warning("artifact pruning stopped: could not reach artifacts")
    store.delete_events("neenmachine", deleted)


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
            Event(
                "neenmachine",
                kind,
                title,
                None if kind == "deploy" else "/",
                scope,
                None,
                at,
                external_id,
                {},
            )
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
    events, next_cursor = _diff(
        _dashboard(),
        usage.free / usage.total * 100,
        threshold,
        cursor,
        utc_timestamp(datetime.now(UTC)),
    )
    events += _poll_artifacts()
    _prune_artifacts()
    return events, next_cursor
