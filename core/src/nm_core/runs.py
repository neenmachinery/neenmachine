"""Per-service run receipts. Store only safe metadata, never payloads or secrets."""

import errno
import os
import shutil
import sqlite3
import stat
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ._validation import service_slug
from .config import data_dir
from .db import connect, transaction
from .manifest import Manifest

_SUMMARY_LIMIT = 240
_ARTIFACTS = "run-artifacts"
# The dashboard's last result per schedule survives receipt retention.
_UPSERT_SCHEDULE_RUN = (
    "INSERT INTO schedule_runs (name, last_run_at, status) VALUES (?, ?, ?) "
    "ON CONFLICT(name) DO UPDATE SET last_run_at=excluded.last_run_at, "
    "status=excluded.status"
)
_TRANSITIONS = {
    "queued": {"running", "canceled"},
    "running": {"succeeded", "failed", "canceled"},
}


@dataclass(frozen=True, slots=True)
class Receipt:
    id: int
    trigger: str
    schedule: str | None
    status: str
    queued_at: str
    started_at: str | None
    finished_at: str | None
    summary: str
    log_pointer: str | None


# Every sqlite_schema object _ensure_schema creates in a service database.
SCHEMA_OBJECTS = ("run_receipts", "run_receipts_finished", "schedule_runs")


def _ensure_schema(db: sqlite3.Connection) -> None:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS run_receipts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trigger TEXT NOT NULL,
            schedule TEXT,
            status TEXT NOT NULL,
            queued_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            summary TEXT NOT NULL CHECK (length(summary) <= 240),
            log_pointer TEXT
        );
        CREATE INDEX IF NOT EXISTS run_receipts_finished
            ON run_receipts (finished_at DESC, id DESC) WHERE finished_at IS NOT NULL;
        CREATE TABLE IF NOT EXISTS schedule_runs (
            name TEXT PRIMARY KEY, last_run_at TEXT NOT NULL, status TEXT NOT NULL
        );
    """)


def _remove_artifacts(directory: Path, ids: list[int]) -> None:
    # Anchor cleanup to real directories; never follow links into another tree.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        service_fd = os.open(directory, flags)
    except FileNotFoundError:
        return
    try:
        try:
            root_fd = os.open(_ARTIFACTS, flags, dir_fd=service_fd)
        except OSError as exc:
            if exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
                return
            raise
        try:
            for run_id in ids:
                name = str(run_id)
                try:
                    mode = os.stat(name, dir_fd=root_fd, follow_symlinks=False).st_mode
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(mode):
                    shutil.rmtree(name, dir_fd=root_fd)
                else:
                    os.unlink(name, dir_fd=root_fd)
        finally:
            os.close(root_fd)
    finally:
        os.close(service_fd)


class Runs:
    """Run lifecycle for one manifest, backed by its service database.

    Only pass operator-authored labels, summaries, and log pointers. Never pass
    payloads, secrets, or exception messages (except SafeError) in any field.
    Summaries are truncated to 240 characters; log pointers are optional opaque
    references, not log data.
    The scheduler uses a filename relative to NM_LOG_DIR. A service manifest
    sets run_retention (default 100) to cap completed receipts by finish time.
    """

    def __init__(
        self,
        manifest: Manifest,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._service = service_slug(manifest.name)
        self._keep = manifest.run_retention
        if type(self._keep) is not int or self._keep < 1:
            raise ValueError("run_retention must be a positive integer")
        self._clock = clock

    @property
    def _directory(self) -> Path:
        return data_dir() / self._service

    def _timestamp(self) -> str:
        now = self._clock()
        if now.utcoffset() is None:
            raise ValueError("run clock must be timezone-aware")
        return now.astimezone(UTC).isoformat()

    def reconcile_interrupted(self) -> None:
        """Fail prior-process receipts and prune completed history.

        In a single-process service without a scheduler, call this once in
        lifespan startup, before accepting work. The scheduler calls it at
        startup for services that use it. Never call it from request handlers.
        """
        with closing(connect(self._service)) as db:
            _ensure_schema(db)
            with transaction(db, write=True):
                db.executemany(
                    _UPSERT_SCHEDULE_RUN,
                    db.execute(
                        "SELECT schedule, COALESCE(started_at, queued_at), 'error' "
                        "FROM run_receipts WHERE status IN ('queued', 'running') "
                        "AND schedule IS NOT NULL ORDER BY id"
                    ),
                )
                db.execute(
                    "UPDATE run_receipts SET status = 'failed', finished_at = ?, "
                    "summary = 'interrupted: process exited' "
                    "WHERE status IN ('queued', 'running')",
                    (self._timestamp(),),
                )
                self._prune(db)

    def queue(
        self,
        trigger: str,
        *,
        schedule: str | None = None,
        summary: str = "",
        log_pointer: str | None = None,
    ) -> int:
        """Create a queued receipt and return its ID. A schedule trigger needs a name."""
        if trigger == "schedule":
            if schedule is None or not schedule.strip():
                raise ValueError("schedule trigger needs a schedule name")
        elif trigger not in {"manual", "webhook"} or schedule is not None:
            raise ValueError("expected a manual, webhook, or named schedule trigger")
        with closing(connect(self._service)) as db:
            _ensure_schema(db)
            with transaction(db, write=True):
                cursor = db.execute(
                    "INSERT INTO run_receipts "
                    "(trigger, schedule, status, queued_at, summary, log_pointer) "
                    "VALUES (?, ?, 'queued', ?, ?, ?)",
                    (
                        trigger,
                        schedule,
                        self._timestamp(),
                        summary[:_SUMMARY_LIMIT],
                        log_pointer,
                    ),
                )
                return cursor.lastrowid

    def transition(
        self, run_id: int, status: str, *, summary: str | None = None
    ) -> None:
        """Change state or raise ValueError. On finish, keep the newest terminal receipts.

        Queued and running receipts are never pruned. Stop writing artifacts before
        finishing or canceling a run. Retention unlinks artifacts before committing
        receipt deletion, so a retry can clean up after a partial filesystem failure.
        """
        with closing(connect(self._service)) as db:
            _ensure_schema(db)
            with transaction(db, write=True):
                row = db.execute(
                    "SELECT status, schedule, started_at FROM run_receipts WHERE id = ?",
                    (run_id,),
                ).fetchone()
                if row is None:
                    raise ValueError("unknown run receipt")
                previous, schedule, started_at = row
                if status not in _TRANSITIONS.get(previous, ()):
                    raise ValueError(f"invalid run transition from {previous}")
                now = self._timestamp()
                finished = status != "running"
                db.execute(
                    "UPDATE run_receipts SET status = ?, started_at = ?, finished_at = ?, "
                    "summary = COALESCE(?, summary) WHERE id = ?",
                    (
                        status,
                        started_at if finished else now,
                        now if finished else None,
                        None if summary is None else summary[:_SUMMARY_LIMIT],
                        run_id,
                    ),
                )
                if schedule is not None and status in {"succeeded", "failed"}:
                    db.execute(
                        _UPSERT_SCHEDULE_RUN,
                        (
                            schedule,
                            started_at,
                            "ok" if status == "succeeded" else "error",
                        ),
                    )
                if finished:
                    self._prune(db)

    def _prune(self, db: sqlite3.Connection) -> None:
        expired = db.execute(
            "SELECT id FROM run_receipts WHERE finished_at IS NOT NULL "
            "ORDER BY finished_at DESC, id DESC LIMIT -1 OFFSET ?",
            (min(self._keep, 2**63 - 1),),
        ).fetchall()
        if expired:
            _remove_artifacts(self._directory, [run[0] for run in expired])
            db.executemany("DELETE FROM run_receipts WHERE id = ?", expired)

    def artifact_dir(self, run_id: int) -> Path:
        """Return the run-owned directory. Create it as needed for a live receipt only.

        Keep shared files and logs outside this directory; retention removes it.
        """
        if type(run_id) is not int or run_id < 1:
            raise ValueError("run ID must be a positive integer")
        return self._directory / _ARTIFACTS / str(run_id)

    def recent(self, limit: int = 20) -> list[Receipt]:
        """Read the newest queued receipts first, without creating a DB or tables."""
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        path = self._directory / f"{self._service}.db"
        if not path.exists():
            return []
        try:
            with closing(
                sqlite3.connect(
                    f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.2
                )
            ) as db:
                rows = db.execute(
                    "SELECT id, trigger, schedule, status, queued_at, started_at, finished_at, "
                    "summary, log_pointer FROM run_receipts ORDER BY id DESC LIMIT ?",
                    (min(limit, 2**63 - 1),),
                )
                return [Receipt(*row) for row in rows]
        except sqlite3.OperationalError as exc:
            if str(exc) == "no such table: run_receipts":
                return []
            raise
