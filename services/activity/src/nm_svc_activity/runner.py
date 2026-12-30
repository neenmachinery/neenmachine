import logging
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from nm_core.db import connect, transaction
from nm_core.errors import SafeError
from nm_core.github import GitHubError

from . import detail, github, linear, neenmachine, store
from .model import Event, NotConfigured, utc_timestamp

_REPO_ROOT = Path(__file__).resolve().parents[4]
# Events per source whose detail panel is prefetched after each poll: this many of the
# newest by time, plus up to this many the poll just stored (a push can arrive hours late).
_WARM_EVENTS = 20
# The detail cache is per process: the first GitHub poll after a start also warms the
# newest stored pushes and closed PRs (24 h TTL): a push stored hours late sorts below the
# newest 20 by time, so no later poll warms it.
_SETTLED_KINDS = ("push", "pr_merged", "pr_closed")
_WARM_SETTLED = 50
_settled_warmed = False


def run_poll(
    source: str, poll: Callable[[str | None], tuple[list[Event], str | None]]
) -> list[dict] | None:
    """Store one poll's events and return the ones it added, newest stored first (bounded).

    Returns None when the source is not configured.
    """
    started = utc_timestamp(datetime.now(UTC))
    with closing(connect("activity")) as db:
        cursor = db.execute(
            "SELECT cursor FROM source_state WHERE name = ?", (source,)
        ).fetchone()[0]
        last_id = db.execute("SELECT coalesce(max(id), 0) FROM events").fetchone()[0]
        try:
            events, cursor = poll(cursor)
            with transaction(db, write=True):
                store.upsert_events(db, events)
                db.execute(
                    """
                    UPDATE source_state SET cursor = ?, last_polled_at = ?, last_success_at = ?,
                        status = 'ok', error = NULL WHERE name = ?
                    """,
                    (cursor, started, utc_timestamp(datetime.now(UTC)), source),
                )
            store.changed()
        except NotConfigured:
            with transaction(db, write=True):
                db.execute(
                    "UPDATE source_state SET last_polled_at = ?, status = 'not_configured', error = NULL WHERE name = ?",
                    (started, source),
                )
            return None
        except Exception as exc:  # noqa: BLE001 - isolate source callbacks
            error = (
                str(exc) if isinstance(exc, GitHubError) else f"{source} poll failed"
            )
            with transaction(db, write=True):
                db.execute(
                    "UPDATE source_state SET last_polled_at = ?, status = 'failed', error = ? WHERE name = ?",
                    (started, error, source),
                )
            # The scheduler records a failed receipt and continues with the other jobs.
            raise SafeError(error) from None
        rows = db.execute(
            f"SELECT {store.EVENT_COLUMNS} FROM events WHERE id > ? AND source = ? ORDER BY id DESC LIMIT ?",
            (last_id, source, _WARM_EVENTS),
        )
        return [dict(row) for row in rows]


def _settled_since_start(source: str) -> list[dict]:
    """The newest stored settled GitHub events, once per process (bounded)."""
    global _settled_warmed
    if source != "github" or _settled_warmed:
        return []
    _settled_warmed = True
    # shortcut: newest by store order, not "stored in the last 24 h" (no stored-at column).
    with closing(connect("activity")) as db:
        rows = db.execute(
            f"SELECT {store.EVENT_COLUMNS} FROM events WHERE source = 'github' AND kind IN"
            f" ({','.join('?' * len(_SETTLED_KINDS))}) ORDER BY id DESC LIMIT ?",
            (*_SETTLED_KINDS, _WARM_SETTLED),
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
        settled = _settled_since_start(source)
        events = {event["id"]: event for event in added + newest + settled}
        detail.warm(list(events.values()), _REPO_ROOT)
    except Exception:  # warming is best effort; the poll already succeeded
        logging.getLogger("nm_core.activity.runner").exception(
            "activity detail warm failed"
        )


def poll_github() -> None:
    _poll_and_warm("github", github.poll)


def poll_neenmachine() -> None:
    run_poll("neenmachine", neenmachine.poll)


def poll_linear() -> None:
    _poll_and_warm("linear", linear.poll)
