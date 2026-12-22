"""Publish verified sets of online SQLite snapshots on a separate device."""

import fcntl
import logging
import os
import re
import shutil
import sqlite3
import stat
from collections.abc import Iterable
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from .config import data_dir
from .errors import SafeError
from .manifest import Manifest

_LOG = logging.getLogger(__name__)
_STAMP = "%Y%m%dT%H%M%S.%fZ"
_SET = re.compile(r"nm-backup-([0-9]{8}T[0-9]{6}\.[0-9]{6}Z)")
_KEEP = 30


class BackupError(SafeError, ValueError):
    """Fixed text, OS strerror, or SQLite messages; never paths or data."""


class NoCompleteBackupError(BackupError):
    """The backup destination is usable, but contains no complete sets yet."""


@contextmanager
def _destination(data: Path, configured: str | None):
    if not configured:
        raise ValueError("set NM_BACKUP_DIR to an existing directory on the backup SSD")
    root = Path(configured)
    if not root.is_absolute() or "\x00" in configured:
        raise ValueError("NM_BACKUP_DIR must be an absolute directory")
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        raise ValueError(
            f"cannot open NM_BACKUP_DIR directory: {exc.strerror}"
        ) from None
    try:
        try:
            source = data.stat()
        except OSError as exc:
            raise ValueError(f"cannot access NM_DATA_DIR: {exc.strerror}") from None
        if not stat.S_ISDIR(source.st_mode):
            raise ValueError("NM_DATA_DIR is not a directory")
        if os.fstat(fd).st_dev == source.st_dev:
            raise ValueError("NM_BACKUP_DIR is on the same device as NM_DATA_DIR")
        if not os.access(".", os.R_OK | os.W_OK | os.X_OK, dir_fd=fd):
            raise ValueError("NM_BACKUP_DIR must be readable, writable and searchable")
        yield root, fd
    finally:
        os.close(fd)


def set_timestamp(name: str) -> datetime | None:
    """Parse a published backup set name; reject pending or malformed names."""
    match = _SET.fullmatch(name)
    if match is not None:
        try:
            return datetime.strptime(match[1], _STAMP).replace(tzinfo=UTC)
        except ValueError:
            pass
    return None


def _complete_sets(fd: int) -> list[tuple[datetime, str]]:
    sets = []
    for name in os.listdir(fd):
        stamp = set_timestamp(name)
        if stamp is None:
            continue
        try:
            mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(mode):
            sets.append((stamp, name))
    return sorted(sets, reverse=True)


def latest_backup(data: Path, configured: str | None) -> datetime:
    """Return the newest published set's UTC completion time, without writing."""
    with _destination(data, configured) as (_, fd):
        sets = _complete_sets(fd)
    if not sets:
        raise NoCompleteBackupError(
            "no complete backup sets yet; run bin/nm backup from deploy"
        )
    return sets[0][0]


def backup_is_stale(
    data: Path,
    configured: str | None,
    max_age: timedelta,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True when the destination is usable and has no complete set within max_age.

    Reuses latest_backup: an empty valid destination is stale, while destination
    or OS errors propagate so callers do not treat an unmounted drive as empty.
    """
    try:
        completed = latest_backup(data, configured)
    except NoCompleteBackupError:
        return True
    current = datetime.now(UTC) if now is None else now
    return current - completed > max_age


def _snapshot(source: Path, target: Path) -> None:
    with (
        closing(
            sqlite3.connect(source.absolute().as_uri() + "?mode=ro", uri=True)
        ) as db,
        closing(
            sqlite3.connect(target.absolute().as_uri() + "?mode=rw", uri=True)
        ) as copy,
    ):
        # Pin a read transaction so concurrent WAL commits do not restart the backup.
        db.execute("BEGIN")
        db.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        db.backup(copy, pages=256)
        if copy.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
            raise ValueError("could not make a standalone SQLite snapshot")
        if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity_check failed")


def create_backup(manifests: Iterable[Manifest]) -> Path:
    """Create a full set, or raise after logging why it failed."""
    data = data_dir()
    try:
        with _destination(data, os.environ.get("NM_BACKUP_DIR")) as (root, fd):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("another backup is running") from None
            completed = _write_set(manifests, data, root, fd)
            _LOG.info("published backup set %s", completed)
            for _, name in _complete_sets(fd)[_KEEP:]:
                # Hide before removing files so an interrupted prune is never complete.
                discarded = f".prune-{uuid4().hex}"
                os.rename(name, discarded, src_dir_fd=fd, dst_dir_fd=fd)
                shutil.rmtree(discarded, dir_fd=fd)
            return root / completed
    except (ValueError, OSError, sqlite3.Error) as exc:
        reason = exc.strerror if isinstance(exc, OSError) else exc
        _LOG.error("backup failed: %s", reason)
        raise BackupError(reason) from None


def _write_set(manifests: Iterable[Manifest], data: Path, root: Path, fd: int) -> str:
    pending = f".pending-{uuid4().hex}"
    os.mkdir(pending, mode=0o700, dir_fd=fd)
    try:
        count = 0
        for manifest in manifests:
            filename = f"{manifest.name}.db"
            source = data / manifest.name / filename
            try:
                mode = source.stat().st_mode
            except FileNotFoundError:
                continue  # Service has not created a database.
            try:
                if not stat.S_ISREG(mode):
                    raise ValueError("database path is not a regular file")
                # Create only on the validated device, and require it to exist in SQLite.
                target = f"{pending}/{filename}"
                os.close(
                    os.open(
                        target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd
                    )
                )
                _snapshot(source, root / target)
            except (OSError, ValueError, sqlite3.Error) as exc:
                detail = exc.strerror if isinstance(exc, OSError) else exc
                raise ValueError(f"{manifest.name}: {detail}") from None
            count += 1
        if not count:
            raise ValueError("no service databases found in NM_DATA_DIR")
        completed = f"nm-backup-{datetime.now(UTC).strftime(_STAMP)}"
        os.rename(pending, completed, src_dir_fd=fd, dst_dir_fd=fd)
        return completed
    except BaseException:
        try:
            shutil.rmtree(pending, dir_fd=fd)
        except FileNotFoundError:
            pass
        except OSError as exc:
            _LOG.error("could not clean up temporary backup: %s", exc.strerror)
        raise
