import logging
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from nm_core.github import GitHubError

from . import detail, github, linear, neenmachine, store
from .model import Event, NotConfigured, utc_timestamp

_REPO_ROOT = Path(__file__).resolve().parents[4]
# Newest GitHub events whose detail panel is prefetched after each poll.
_WARM_EVENTS = 20


def run_poll(
    source: str, poll: Callable[[str | None], tuple[list[Event], str | None]]
) -> None:
    started = utc_timestamp(datetime.now(UTC))
    with closing(store.open_db()) as db:
        cursor = db.execute(
            "SELECT cursor FROM source_state WHERE name = ?", (source,)
        ).fetchone()[0]
        try:
            events, cursor = poll(cursor)
            with db:
                store.upsert_events(db, events)
                db.execute(
                    """
                    UPDATE source_state SET cursor = ?, last_polled_at = ?, last_success_at = ?,
                        status = 'ok', error = NULL WHERE name = ?
                    """,
                    (cursor, started, utc_timestamp(datetime.now(UTC)), source),
                )
        except NotConfigured:
            with db:
                db.execute(
                    "UPDATE source_state SET last_polled_at = ?, status = 'not_configured', error = NULL WHERE name = ?",
                    (started, source),
                )
        except Exception as exc:  # noqa: BLE001 - isolate source callbacks
            error = (
                str(exc) if isinstance(exc, GitHubError) else f"{source} poll failed"
            )
            with db:
                db.execute(
                    "UPDATE source_state SET last_polled_at = ?, status = 'failed', error = ? WHERE name = ?",
                    (started, error, source),
                )
            # The scheduler records a failed receipt and continues with the other jobs.
            raise RuntimeError(error) from None


def poll_github() -> None:
    run_poll("github", github.poll)
    try:
        events = store.list_events(
            source="github", kinds=set(), q=None, before=None, limit=_WARM_EVENTS
        )["events"]
        detail.warm(events, _REPO_ROOT)
    except Exception:  # warming is best effort; the poll already succeeded
        logging.getLogger(__name__).exception("activity detail warm failed")


def poll_neenmachine() -> None:
    run_poll("neenmachine", neenmachine.poll)


def poll_linear() -> None:
    run_poll("linear", linear.poll)
