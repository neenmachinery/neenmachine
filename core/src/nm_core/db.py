"""One SQLite database per service."""

import sqlite3

from ._validation import service_slug
from .config import data_dir


def connect(service: str) -> sqlite3.Connection:
    """Open <data_dir>/<service>/<service>.db in WAL mode. Caller closes it."""
    service_slug(service)
    directory = data_dir() / service
    directory.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(directory / f"{service}.db")
    try:
        if connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise sqlite3.OperationalError("could not enable WAL mode")
    except sqlite3.Error:
        connection.close()
        raise
    return connection
