import logging
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from nm_core.github import GitHubError

from . import detail, github, linear, neenmachine, store
from .model import Event, NotConfigured, utc_timestamp

_REPO_ROOT = Path(__file__).resolve().parents[4]
# Events per source whose detail panel is prefetched after each poll: this many of the
# newest by time, plus up to this many the poll just stored (a push can arrive hours late).
_WARM_EVENTS = 20


def run_poll(
    source: str, poll: Callable[[str | None], tuple[list[Event], str | None]]
) -> list[dict] | None:
    """Store one poll's events and return the ones it added, newest stored first (bounded).

    Returns None when the source is not configured.
    """
    started = utc_timestamp(datetime.now(UTC))
    with closing(store.open_db()) as db:
        cursor = db.execute(
            "SELECT cursor FROM source_state WHERE name = ?", (source,)
        ).fetchone()[0]
        last_id = db.execute("SELECT coalesce(max(id), 0) FROM events").fetchone()[0]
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
            return None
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
        rows = db.execute(
            f"SELECT {store.EVENT_COLUMNS} FROM events WHERE id > ? AND source = ? ORDER BY id DESC LIMIT ?",
            (last_id, source, _WARM_EVENTS),
        )
        return [dict(row) for row in rows]


def _poll_and_warm(
    source: str, poll: Callable[[str | None], tuple[list[Event], str | None]]
) -> None:
    added = run_poll(source, poll)
    if added is None:
        return
    try:
        newest = store.list_events(
            source=source, kinds=set(), q=None, before=None, limit=_WARM_EVENTS
        )["events"]
        events = {event["id"]: event for event in added + newest}
        detail.warm(list(events.values()), _REPO_ROOT)
    except Exception:  # warming is best effort; the poll already succeeded
        logging.getLogger(__name__).exception("activity detail warm failed")


def poll_github() -> None:
    _poll_and_warm("github", github.poll)


def poll_neenmachine() -> None:
    run_poll("neenmachine", neenmachine.poll)


def poll_linear() -> None:
    _poll_and_warm("linear", linear.poll)
