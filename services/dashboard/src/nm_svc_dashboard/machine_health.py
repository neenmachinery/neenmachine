"""Validate v1 machine reports and own their lifetime in dashboard.db.

Restore with the normal per-service dashboard.db backup procedure.
"""

import json
import re
from contextlib import closing
from datetime import UTC, datetime, timedelta

from nm_core import db

_ID = re.compile(r"[0-9a-f]{32}")
_LABEL = r"[A-Za-z0-9_][A-Za-z0-9_. -]{0,98}[A-Za-z0-9_.-]|[A-Za-z0-9_]"
_TIME = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})"
_SECTIONS = ("system", "disk", "battery", "scratch", "worktrees", "sync")
_COLLECTION_ERRORS = (
    "system_unavailable",
    "disk_unavailable",
    "battery_unavailable",
    "scratch_size_unavailable",
    "worktrees_size_unavailable",
    "sync_unavailable",
)
_SYNC_ERRORS = (None, "sync_failed", "upload_failed", "free_failed", "worktrees_failed")
_GIB = 1 << 30
_RETENTION_DAYS = 90


class InvalidReport(ValueError):
    pass


class UnsupportedVersion(ValueError):
    pass


class MachineRetired(Exception):
    pass


def _require(valid: bool) -> None:
    if not valid:
        raise InvalidReport


def _keys(value: object, keys: str) -> None:
    _require(type(value) is dict and value.keys() == set(keys.split()))


def _matches(value: object, pattern: str | re.Pattern) -> bool:
    return type(value) is str and re.fullmatch(pattern, value) is not None


def _uint(value: object, limit: int = (1 << 63) - 1) -> None:
    _require(type(value) is int and 0 <= value <= limit)


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _time(value: object) -> datetime:
    _require(_matches(value, _TIME))
    # fromisoformat normalizes out-of-range offset minutes rather than rejecting them.
    _require(value.endswith("Z") or int(value[-2:]) < 60)
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
    except ValueError, OverflowError:
        raise InvalidReport from None


def _paths(value: dict, *, scratch: bool, mode: str) -> None:
    if scratch:
        _keys(value, "path bytes largest")
        root = "~/.zeta/scratch"
        prefix = re.escape(root) + r"/(?:lanes/)?"
    else:
        _keys(value, "path bytes count largest")
        _uint(value["count"])
        root = "$ZETA_REPOS/.worktrees"
        prefix = re.escape("$REPO/.worktrees/")
    _require(value["path"] == root)
    _uint(value["bytes"])
    largest = value["largest"]
    _require(type(largest) is list and len(largest) <= (5 if mode == "named" else 0))
    for row in largest:
        _keys(row, "path bytes")
        _require(_matches(row["path"], prefix + "(?:" + _LABEL + ")"))
        _uint(row["bytes"])
    value["largest"] = sorted(largest, key=lambda row: row["bytes"], reverse=True)


def _validate(report: object, received_at: datetime) -> dict:
    _require(type(report) is dict and type(report.get("version")) is int)
    if report["version"] != 1:
        raise UnsupportedVersion
    report = dict(report)
    errors = report.pop("collection_errors", [])
    _keys(
        report, "version machine_id name observed_at path_detail " + " ".join(_SECTIONS)
    )
    _require(_matches(report["machine_id"], _ID))
    _require(
        _matches(report["name"], r"[A-Za-z0-9_][A-Za-z0-9_ -]{0,99}")
        and report["name"] == report["name"].strip()
    )
    mode = report["path_detail"]
    _require(mode in ("named", "aggregate"))
    observed = _time(report["observed_at"])
    _require(abs(observed - received_at) <= timedelta(hours=24))
    report["observed_at"] = _stamp(observed)
    _require(type(errors) is list and len(errors) <= len(_COLLECTION_ERRORS))
    _require(all(error in _COLLECTION_ERRORS for error in errors))
    _require(len(set(errors)) == len(errors))
    report["collection_errors"] = errors

    if (system := report["system"]) is not None:
        _keys(system, "os os_version uptime_seconds")
        _require(system["os"] == "macOS")
        _require(_matches(system["os_version"], r"[0-9]{1,3}(?:\.[0-9]{1,3}){0,2}"))
        _uint(system["uptime_seconds"], 10 * 365 * 86400)
    if (disk := report["disk"]) is not None:
        _keys(disk, "path total_bytes free_bytes")
        _require(disk["path"] == "/")
        _uint(disk["total_bytes"])
        _require(disk["total_bytes"] > 0)
        _uint(disk["free_bytes"], disk["total_bytes"])
    if (battery := report["battery"]) is not None:
        _keys(battery, "maximum_capacity_percent cycle_count condition")
        _uint(battery["maximum_capacity_percent"], 100)
        _uint(battery["cycle_count"])
        _require(
            battery["condition"]
            in (
                "normal",
                "service_recommended",
                "replace_soon",
                "replace_now",
                "service_battery",
            )
        )
    for section in ("scratch", "worktrees"):
        if (value := report[section]) is not None:
            _require(type(value) is dict)
            report[section] = dict(value)
            _paths(report[section], scratch=section == "scratch", mode=mode)
    if (sync := report["sync"]) is not None:
        counters = "failed_count uploaded_bytes freed_bytes worktrees_removed worktrees_freed_bytes"
        _keys(sync, "started_at finished_at ok error_code " + counters)
        started, finished = _time(sync["started_at"]), _time(sync["finished_at"])
        _require(started <= finished)
        _require(type(sync["ok"]) is bool and sync["error_code"] in _SYNC_ERRORS)
        for key in counters.split():
            _uint(sync[key])
        report["sync"] = {
            **sync,
            "started_at": _stamp(started),
            "finished_at": _stamp(finished),
        }
    return report


def initialize() -> None:
    with closing(db.connect("dashboard")) as conn, db.transaction(conn, write=True):
        conn.execute("""
            CREATE TABLE IF NOT EXISTS machines (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                path_detail TEXT NOT NULL CHECK (path_detail IN ('named','aggregate')),
                first_seen_at TEXT NOT NULL,
                last_report_at TEXT NOT NULL,
                retired_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS machine_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                machine_id TEXT NOT NULL REFERENCES machines(id),
                observed_at TEXT NOT NULL,
                received_at TEXT NOT NULL,
                disk_total_bytes INTEGER,
                disk_free_bytes INTEGER,
                sync_ok INTEGER,
                detail_json TEXT NOT NULL,
                UNIQUE(machine_id, observed_at)
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS machine_reports_machine_time
            ON machine_reports(machine_id, observed_at DESC)
        """)


def record(report: object, received_at: datetime) -> bool:
    """Store validated detail; return False for a duplicate without refreshing it."""
    report = _validate(report, received_at)
    machine_id, observed = report["machine_id"], report["observed_at"]
    received = _stamp(received_at)
    disk, sync = report["disk"], report["sync"]
    with closing(db.connect("dashboard")) as conn, db.transaction(conn, write=True):
        machine = conn.execute(
            "SELECT retired_at FROM machines WHERE id = ?", (machine_id,)
        ).fetchone()
        if machine is not None and machine["retired_at"] is not None:
            raise MachineRetired
        if machine is None:
            conn.execute(
                """
                INSERT INTO machines (id, name, path_detail, first_seen_at, last_report_at)
                VALUES (?, ?, ?, ?, ?)
            """,
                (machine_id, report["name"], report["path_detail"], received, received),
            )
        added = conn.execute(
            """
            INSERT INTO machine_reports (machine_id, observed_at, received_at,
                disk_total_bytes, disk_free_bytes, sync_ok, detail_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (machine_id, observed_at) DO NOTHING
        """,
            (
                machine_id,
                observed,
                received,
                disk and disk["total_bytes"],
                disk and disk["free_bytes"],
                sync and sync["ok"],
                json.dumps(report),
            ),
        )
        if added.rowcount and machine is not None:
            conn.execute(
                """
                UPDATE machines SET name = ?, path_detail = ?, last_report_at = ?
                WHERE id = ? AND last_report_at <= ?
            """,
                (report["name"], report["path_detail"], received, machine_id, received),
            )
        return added.rowcount == 1


def _disk_warning(disk: dict | None) -> str | None:
    if disk is None:
        return None
    free, total = disk["free_bytes"], disk["total_bytes"]
    if free < 10 * _GIB or free * 20 < total:
        return "critical disk"
    if free < 25 * _GIB or free * 10 < total:
        return "low disk"
    return None


def _status(machine: dict, now: datetime) -> tuple[str, list[str]]:
    if machine["retired_at"] is not None:
        return "retired", []
    stale = now - datetime.fromisoformat(machine["last_report_at"]) > timedelta(
        hours=36
    )
    warnings = []
    if (detail := machine["latest"]) is not None:
        if (disk_warning := _disk_warning(detail["disk"])) is not None:
            warnings.append(disk_warning)
        if (sync := detail["sync"]) is not None and not sync["ok"]:
            warnings.append("sync failed")
    if stale:
        warnings.append("stale")
    elif detail is not None:
        warnings.extend(
            label
            for key, label in (
                ("disk", "disk unavailable"),
                ("sync", "sync result unavailable"),
                ("battery", "battery unavailable"),
            )
            if detail[key] is None
        )

    if "critical disk" in warnings:
        return "critical", warnings
    if "low disk" in warnings or "sync failed" in warnings:
        return "warning", warnings
    if stale:
        return "stale", warnings
    return "healthy", warnings


def list_machines(now: datetime, include_retired: bool = False) -> list[dict]:
    """Newest receipt first; latest detail and newest valid disk point per UTC day."""
    with closing(db.connect("dashboard")) as conn, db.transaction(conn):
        cards = []
        for row in conn.execute(
            """
            SELECT * FROM machines WHERE ? OR retired_at IS NULL
            ORDER BY last_report_at DESC, id
        """,
            (include_retired,),
        ):
            card = dict(row)
            latest = conn.execute(
                """
                SELECT detail_json FROM machine_reports WHERE machine_id = ?
                ORDER BY received_at DESC, id DESC LIMIT 1
            """,
                (row["id"],),
            ).fetchone()
            card["latest"] = json.loads(latest["detail_json"]) if latest else None
            points = conn.execute(
                """
                SELECT observed_at, disk_total_bytes, disk_free_bytes
                FROM machine_reports WHERE machine_id = ? AND observed_at IN (
                    SELECT max(observed_at) FROM machine_reports
                    WHERE machine_id = ? AND disk_total_bytes IS NOT NULL
                    GROUP BY substr(observed_at, 1, 10)
                    ORDER BY max(observed_at) DESC LIMIT ?
                ) ORDER BY observed_at
            """,
                (row["id"], row["id"], _RETENTION_DAYS),
            )
            card["history"] = [dict(point) for point in points]
            card["state"], card["warnings"] = _status(card, now)
            cards.append(card)
        return cards


def set_retired(machine_id: str, retired: bool, now: datetime) -> bool:
    """Set the retirement flag; return False when the machine does not exist."""
    if not _matches(machine_id, _ID):
        return False
    with closing(db.connect("dashboard")) as conn, db.transaction(conn, write=True):
        return (
            conn.execute(
                """
            UPDATE machines SET retired_at = CASE WHEN ? THEN coalesce(retired_at, ?) END
            WHERE id = ?
        """,
                (retired, _stamp(now), machine_id),
            ).rowcount
            == 1
        )


def prune(now: datetime | None = None) -> None:
    cutoff = _stamp((now or datetime.now(UTC)) - timedelta(days=_RETENTION_DAYS))
    with closing(db.connect("dashboard")) as conn, db.transaction(conn, write=True):
        conn.execute("DELETE FROM machine_reports WHERE received_at < ?", (cutoff,))
