"""Shared JSON lines logging for one service process."""

import json
import logging
from datetime import UTC, datetime

from ._validation import service_slug
from .config import log_dir


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(
            {
                "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
                "level": record.levelname,
                "logger": record.name,
                "message": record.getMessage(),
            }
        )


def configure_logging(service: str) -> logging.Logger:
    """Set up nm_core logs to stderr and <log_dir>/<service>.log; return a service logger.

    Call once per process at startup, after loading .env. Do not log secrets.
    """
    service_slug(service)
    directory = log_dir()
    directory.mkdir(parents=True, exist_ok=True)
    handlers = (
        logging.FileHandler(directory / f"{service}.log", encoding="utf-8"),
        logging.StreamHandler(),
    )
    root = logging.getLogger("nm_core")
    root.setLevel(logging.INFO)
    root.propagate = False
    for handler in root.handlers[:]:
        root.removeHandler(handler)
        handler.close()
    for handler in handlers:
        handler.setFormatter(_JsonFormatter())
        root.addHandler(handler)
    return root.getChild(service)
