"""Service notification interface; delivery is log-only."""

import logging


def notify(title: str, body: str, level: str = "INFO") -> None:
    """Log a notification after configure_logging; level is a Python logging level name."""
    logging.getLogger(__name__).log(
        logging.getLevelNamesMapping()[level.upper()], "%s: %s", title, body
    )
