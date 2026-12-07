"""One SQLite database per service, and the one transaction and busy rule.

Connections wait up to BUSY_TIMEOUT seconds for a lock. When SQLite is still busy or
locked after that, the helpers raise DatabaseBusy, which nm_core.web maps to HTTP 503.
"""

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ._validation import service_slug
from .config import data_dir

_LOG = logging.getLogger(__name__)

BUSY_TIMEOUT = 5.0  # seconds; sqlite3.connect turns it into SQLite's busy timeout


class DatabaseBusy(Exception):
    """SQLite stayed busy or locked past the timeout; the caller can retry shortly."""


@contextmanager
def _busy() -> Iterator[None]:
    try:
        yield
    except sqlite3.OperationalError as exc:
        # Errors raised by Python code, not SQLite, carry no error code.
        code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise DatabaseBusy("database is busy; retry shortly.") from exc
        raise


def _configure(db: sqlite3.Connection) -> sqlite3.Connection:
    try:
        with _busy():
            db.execute("PRAGMA foreign_keys = ON")
            if db.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise sqlite3.OperationalError("could not enable foreign keys")
        db.row_factory = sqlite3.Row
    except BaseException:
        db.close()
        raise
    return db


def connect(service: str) -> sqlite3.Connection:
    """Open <data_dir>/<service>/<service>.db: WAL, foreign keys on, sqlite3.Row rows.

    Caller closes it.
    """
    service_slug(service)
    directory = data_dir() / service
    directory.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(directory / f"{service}.db", timeout=BUSY_TIMEOUT)
    try:
        with _busy():
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise sqlite3.OperationalError("could not enable WAL mode")
    except BaseException:
        db.close()
        raise
    return _configure(db)


def connect_file(path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    """Open an existing database file with the same rules, without changing its journal."""
    mode = "ro" if read_only else "rw"
    return _configure(
        sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=BUSY_TIMEOUT)
    )


@contextmanager
def transaction(
    db: sqlite3.Connection, *, write: bool = False
) -> Iterator[sqlite3.Connection]:
    """BEGIN (BEGIN IMMEDIATE when write), commit on success, roll back on any error,
    including a failed commit.

    Raises DatabaseBusy when SQLite reports BUSY or LOCKED.
    """
    with _busy():
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield db
            db.commit()
        except BaseException:
            try:
                db.rollback()  # also after a failed commit, so no half transaction stays open
            except sqlite3.Error:
                _LOG.exception("rollback failed; raising the original error")
            raise
