"""Shared JSON lines logging for one service process."""

import json
import logging
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from ._validation import service_slug
from .config import log_dir


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        traceback = []
        if record.exc_info:
            traceback.append(self.formatException(record.exc_info))
        if record.stack_info:
            traceback.append(self.formatStack(record.stack_info))
        if traceback:
            entry["traceback"] = "\n".join(traceback)
        return json.dumps(entry)


def private_log_dir() -> Path:
    """Create log_dir() owner-only (0700), tightening an existing one; return it."""
    directory = log_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    return directory


def configure_logging(service: str) -> logging.Logger:
    """Send nm_core logs to a size-rotated <log_dir>/<service>.log; return a logger.

    Only this file gets them, so each line is written once. Stderr (launchd's
    <service>.err.log) keeps what the process prints outside these loggers, such as
    uvicorn errors and crash tracebacks.

    Call once per process at startup, after loading .env. Do not log secrets.
    """
    service_slug(service)
    handler = RotatingFileHandler(
        private_log_dir() / f"{service}.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(_JsonFormatter())
    root = logging.getLogger("nm_core")
    root.setLevel(logging.INFO)
    root.propagate = False
    for old in root.handlers[:]:
        root.removeHandler(old)
        old.close()
    root.addHandler(handler)
    return root.getChild(service)
