import http.client
import json
import logging
import os
import re
import shutil
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from nm_core.config import data_dir
from nm_core.manifest import LOOPBACK, load_manifest

from . import store
from .model import TASK_KINDS, Event, utc_timestamp

_LOG = logging.getLogger("nm_core.activity.neenmachine")
_ARTIFACTS_MANIFEST = (
    Path(__file__).resolve().parents[4] / "services/artifacts/service.toml"
)
_TASKS_MANIFEST = Path(__file__).resolve().parents[4] / "services/tasks/service.toml"
_TASK_PAGE = 200
_ARTIFACT_LIMIT = 50
# Pages back through a burst of uploads; older ones past the bound are skipped.
_ARTIFACT_PAGE, _ARTIFACT_BOUND = 200, 1000
# shortcut: checks only the newest upload events each poll; page through them if
# uploads ever outgrow this.
_PRUNE_LIMIT = 500
# The same limit as `bin/nm doctor`'s backup check.
_BACKUP_STALE = timedelta(hours=36)


def _dashboard(path: str) -> dict:
    with closing(http.client.HTTPConnection(LOOPBACK, 8100, timeout=5)) as conn:
        conn.request("GET", path)
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError("dashboard is unavailable")
        return json.load(response)


def _event(kind: str, title: str, at: str, identity: tuple, extra: dict) -> Event:
    external_id = json.dumps((kind, *identity), separators=(",", ":"))
    return Event(
        "neenmachine", kind, title, "/", "dashboard", None, at, external_id, extra
    )


def _doctor_edge(doctor: dict, state: list | None) -> tuple[list[Event], list]:
    """The doctor edge, if any, and the sorted failing check names."""
    names, at = doctor["failed_checks"], doctor["checked_at"]
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ValueError("invalid doctor result")
    at = utc_timestamp(datetime.fromisoformat(at))
    failing = sorted(set(names))
    if state is None:
        return [], failing
    # A new failing check is a new edge; a check that recovers while others still
    # fail is not.
    if set(failing) - set(state):
        count = len(failing)
        shown = ", ".join(failing[:3]) + (f" +{count - 3}" if count > 3 else "")
        extra = {"failed_checks": ", ".join(failing), "failed_count": count}
        return [
            _event("doctor_failed", f"doctor failed: {shown}", at, (at,), extra)
        ], failing
    if state and not failing:
        return [_event("doctor_ok", "doctor passes again", at, (at,), {})], failing
    return [], failing


def _backup_edge(
    newest: str, state: bool | None, now: datetime
) -> tuple[list[Event], bool]:
    """The backup edge, if any, and whether the newest backup is stale.

    The observation time is part of the identity: the newest set can be removed and
    the age fall back to an older stamp that already had an edge.
    """
    newest_at = datetime.fromisoformat(newest)
    stale = now - newest_at > _BACKUP_STALE
    if state is None or stale == state:
        return [], stale
    stamp, seen = utc_timestamp(newest_at), utc_timestamp(now)
    if stale:
        at = utc_timestamp(newest_at + _BACKUP_STALE)
        title, kind = "no complete backup for over 36 h", "backup_stale"
    else:
        at, title, kind = stamp, "backups are current again", "backup_ok"
    return [_event(kind, title, at, (stamp, seen), {})], stale


def _diff_checks(
    checks: dict | None, previous: dict | None, now: datetime
) -> tuple[list[Event], dict]:
    """Edge events for doctor and backup age, and their next state.

    State is the failing doctor check names and whether the backup is stale. An
    unknown value keeps the old state; the first known value sets it silently.
    """
    old = previous or {}
    doctor_state, backup_state = old.get("doctor_failed"), old.get("backup_stale")
    events: list[Event] = []
    doctor = checks.get("doctor") if checks else None
    if doctor is not None:
        found, doctor_state = _doctor_edge(doctor, doctor_state)
        events += found
    newest = (checks.get("backup") or {}).get("newest_at") if checks else None
    if newest is not None:
        found, backup_state = _backup_edge(newest, backup_state, now)
        events += found
    return events, {"doctor_failed": doctor_state, "backup_stale": backup_state}


def _poll_checks(previous: dict | None, now: datetime) -> tuple[list[Event], dict]:
    try:
        checks = _dashboard("/api/checks")
        return _diff_checks(checks, previous, now)
    except (
        OSError,
        http.client.HTTPException,
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
    ):
        _LOG.warning("skipping doctor and backup activity: could not read checks")
        return _diff_checks(None, previous, now)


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
        except ValueError, OverflowError:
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


def _scratch_folder(body: object) -> str | None:
    """The id of the root folder named scratch, from a root listing."""
    if not isinstance(body, dict) or not isinstance(body.get("folders"), list):
        raise TypeError("invalid artifacts listing")
    for folder in body["folders"]:
        if isinstance(folder, dict) and folder.get("name") == "scratch":
            folder_id = folder.get("id")
            if not isinstance(folder_id, str) or not re.fullmatch(
                r"[0-9a-f]{32}", folder_id
            ):
                raise TypeError("invalid artifacts folder")
            return folder_id
    return None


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
            files = f"{manifest.route}/api/files?limit={limit}"
            # Synced scratch files would flood the feed and push real uploads past the bound.
            conn.request("GET", f"{manifest.route}/api/files?folder=&limit=1")
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError("artifacts is unavailable")
            scratch = _scratch_folder(json.load(response))
            if scratch:
                files += f"&exclude={scratch}"
            for offset in range(0, _ARTIFACT_BOUND, limit):
                conn.request("GET", f"{files}&offset={offset}")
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
    except OSError, http.client.HTTPException, TypeError, ValueError:
        # A partial burst would hide its older pages behind the newer ones next poll.
        _LOG.warning("skipping artifacts activity: could not read artifacts listing")
        return []
    # Pruning removes these; inserting them again would repeat them with new ids.
    cutoff = store.retention_cutoff()
    return [event for event in events if event.occurred_at >= cutoff]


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
    except OSError, http.client.HTTPException, ValueError:
        # Unchecked events wait for the next poll; only proven deletions go.
        _LOG.warning("artifact pruning stopped: could not reach artifacts")
    store.delete_events("neenmachine", deleted)


def _task_page(body: dict, route: str, after: int) -> tuple[list[Event], int]:
    rows, next_after, has_more = body["events"], body["next_after"], body["has_more"]
    if (
        not isinstance(rows, list)
        or len(rows) > _TASK_PAGE
        or type(next_after) is not int
        or type(has_more) is not bool
        or (has_more and len(rows) != _TASK_PAGE)
    ):
        raise ValueError("invalid tasks page")
    events = []
    last = after
    for row in rows:
        seq, kind = row["id"], row["kind"]
        project, ticket = row["project_key"], row["ticket_key"]
        author = row["author"]
        login = author["login"]
        if (
            type(seq) is not int
            # Deleted projects leave holes in the sequence.
            or not last < seq <= 2**63 - 1
            or kind not in TASK_KINDS
            or not re.fullmatch(r"[A-Z][A-Z0-9]{1,9}", project)
            or (login is not None and (not isinstance(login, str) or not login))
        ):
            raise ValueError("invalid tasks row")
        if kind == "project_deleted":
            if ticket is not None:
                raise ValueError("unexpected ticket for deleted project")
            expected_url = f"{route}?view=projects&q={project}"
        else:
            if not re.fullmatch(rf"{project}-[1-9][0-9]{{0,18}}", ticket):
                raise ValueError("invalid tasks ticket key")
            expected_url = f"{route}?view=tickets&project={project}&id={ticket}"

        title, url, at, actor = (
            row["title"],
            row["url"],
            row["occurred_at"],
            author["name"],
        )
        if (
            not isinstance(title, str)
            or not title.strip()
            or not isinstance(actor, str)
            or not actor
            or url != expected_url
            or at != utc_timestamp(datetime.fromisoformat(at))
        ):
            raise ValueError("invalid tasks event")
        title.encode("utf-8")
        actor.encode("utf-8")
        if login is not None:
            login.encode("utf-8")
        events.append(
            Event(
                "neenmachine",
                kind,
                title,
                url,
                project,
                actor,
                at,
                f"task_event:{seq}",
                {},
            )
        )
        last = seq

    if next_after != last:
        raise ValueError("tasks cursor does not match page")
    return events, next_after


def _poll_tasks(after: int) -> tuple[list[Event], int]:
    try:
        manifest = load_manifest(_TASKS_MANIFEST)
        with closing(
            http.client.HTTPConnection(LOOPBACK, manifest.port, timeout=5)
        ) as conn:
            conn.request(
                "GET", f"{manifest.route}/api/events?after={after}&limit={_TASK_PAGE}"
            )
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError("tasks is unavailable")
            return _task_page(json.load(response), manifest.route, after)
    except (
        OSError,
        http.client.HTTPException,
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
        RecursionError,
    ):
        _LOG.warning("skipping tasks activity: could not read tasks events")
        return [], after


def _diff(
    dashboard: dict, free_pct: float, threshold: float, previous: dict | None, now: str
) -> tuple[list[Event], dict]:
    if dashboard.get("error") or not isinstance(dashboard["services"], list):
        raise ValueError("dashboard status is unavailable")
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
    return events, {
        "revision": revision,
        "services": services,
        "runs": runs,
        "disk_low": disk_low,
    }


def poll(cursor: str | None) -> tuple[list[Event], str | None]:
    threshold = float(os.environ.get("NM_ACTIVITY_DISK_LOW_PERCENT", "10"))
    if not 0 <= threshold <= 100:
        raise ValueError("invalid disk threshold")
    usage = shutil.disk_usage(data_dir())
    previous = json.loads(cursor) if cursor else None
    now = datetime.now(UTC)
    events, next_cursor = _diff(
        _dashboard("/api/services"),
        usage.free / usage.total * 100,
        threshold,
        previous,
        utc_timestamp(now),
    )
    check_events, check_state = _poll_checks(previous, now)
    events += check_events
    # Unknown until the first observation: no key, so the first value sets it silently.
    next_cursor |= {
        key: value for key, value in check_state.items() if value is not None
    }
    events += _poll_artifacts()
    _prune_artifacts()
    task_events, next_cursor["tasks_after"] = _poll_tasks(
        previous.get("tasks_after", 0) if previous else 0
    )
    return events + task_events, json.dumps(next_cursor, separators=(",", ":"))
