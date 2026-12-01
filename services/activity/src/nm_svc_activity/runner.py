from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime

from nm_core.github import GitHubError

from . import github, neenmachine, store
from .model import Event, utc_timestamp


class NotConfigured(Exception):
    """A source has no credential or configuration yet."""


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


def poll_neenmachine() -> None:
    run_poll("neenmachine", neenmachine.poll)
