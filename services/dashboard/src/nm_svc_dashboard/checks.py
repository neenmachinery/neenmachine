"""The hourly doctor result and the newest backup time, for failure alerts.

Only check names and the exit status are stored: never doctor's details, which can
name paths, values, or hosts.
"""

import json
import os
import re
import subprocess
from contextlib import closing
from datetime import UTC, datetime

from nm_core import db
from nm_core.backup import latest_backup
from nm_core.config import data_dir
from nm_core.errors import SafeError
from nm_core.web import REPO_ROOT

# Doctor bounds each of its own subprocesses at 10 s.
DOCTOR_TIMEOUT = 180
_NAME = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_. ()-]{0,79}")
_MAX_NAMES = 100


class DoctorRunFailed(SafeError):
    """Doctor did not finish or printed no result; the stored result is kept."""


def initialize() -> None:
    with closing(db.connect("dashboard")) as conn, db.transaction(conn, write=True):
        conn.execute("""
            CREATE TABLE IF NOT EXISTS doctor_result (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                checked_at TEXT NOT NULL,
                exit_status INTEGER NOT NULL,
                failed_checks TEXT NOT NULL
            )
        """)


def _failed_names(stdout: bytes) -> list[str]:
    try:
        body = json.loads(stdout)
    except ValueError:
        raise DoctorRunFailed("doctor printed no result") from None
    names = body.get("failed") if isinstance(body, dict) else None
    if (
        not isinstance(names, list)
        or len(names) > _MAX_NAMES
        or not all(isinstance(name, str) and _NAME.fullmatch(name) for name in names)
    ):
        raise DoctorRunFailed("doctor printed an invalid result")
    return names


def run_doctor() -> None:
    """Scheduled hourly: run the read-only doctor and store its failing check names."""
    try:
        result = subprocess.run(
            [str(REPO_ROOT / "bin" / "nm"), "doctor", "--json"],
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=DOCTOR_TIMEOUT,
            cwd=REPO_ROOT,
        )
    except subprocess.TimeoutExpired:
        raise DoctorRunFailed("doctor timed out") from None
    except OSError:
        raise DoctorRunFailed("doctor could not start") from None
    names = _failed_names(result.stdout)
    if (result.returncode == 0) == bool(names) or result.returncode not in (0, 1):
        raise DoctorRunFailed("doctor exit status does not match its result")
    checked_at = datetime.now(UTC).isoformat()
    with closing(db.connect("dashboard")) as conn, db.transaction(conn, write=True):
        conn.execute(
            "INSERT OR REPLACE INTO doctor_result VALUES (1, ?, ?, ?)",
            (checked_at, result.returncode, json.dumps(names)),
        )


def doctor() -> dict | None:
    """The newest stored doctor result, or None before the first run."""
    with closing(db.connect("dashboard")) as conn:
        row = conn.execute(
            "SELECT checked_at, exit_status, failed_checks FROM doctor_result"
        ).fetchone()
    if row is None:
        return None
    checked_at, exit_status, failed = row
    return {
        "checked_at": checked_at,
        "exit_status": exit_status,
        "failed_checks": json.loads(failed),
    }


def newest_backup() -> str | None:
    """The newest complete backup set time, or None when none can be read."""
    try:
        return latest_backup(data_dir(), os.environ.get("NM_BACKUP_DIR")).isoformat()
    except OSError, ValueError:
        return None
