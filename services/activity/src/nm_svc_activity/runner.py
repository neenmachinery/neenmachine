import json
import logging
import threading
import time
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime

from nm_core.db import connect, transaction
from nm_core.errors import SafeError

from . import detail, github, linear, neenmachine, store
from .model import Event, NotConfigured, utc_timestamp

# Events per source whose detail panel is prefetched after each poll: this many of the
# newest by time, plus up to this many the poll just stored (a push can arrive hours late).
_WARM_EVENTS = 20
# The detail cache is per process: the first GitHub poll after a start also warms the
# newest stored pushes and closed PRs (24 h TTL): a push stored hours late sorts below the
# newest 20 by time, so no later poll warms it.
_SETTLED_KINDS = ("push", "pr_merged", "pr_closed")
_WARM_SETTLED = 50
_settled_warmed = False
# Local feeds are read this often (start to start), so their events reach waiters
# within this many seconds.
FEED_SECONDS = 5.0
STOP_SECONDS = 10.0  # shutdown waits this long for a running feed poll
_LOG = logging.getLogger("nm_core.activity.runner")
# One lock per source_state row: a poll reads, then rewrites the row's cursor.
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock(source: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(source, threading.Lock())


def run_poll(
    source: str, poll: Callable[[str | None], tuple[list[Event], str | None]]
) -> list[dict] | None:
    """Store one poll's events and return the ones it added, newest stored first (bounded).

    Returns None when the source is not configured. Polls of one source never overlap.
    """
    with _lock(source):
        return _run_poll(source, poll)


def _run_poll(
    source: str, poll: Callable[[str | None], tuple[list[Event], str | None]]
) -> list[dict] | None:
    started = utc_timestamp(datetime.now(UTC))
    with closing(connect("activity")) as db:
        cursor = db.execute(
            "SELECT cursor FROM source_state WHERE name = ?", (source,)
        ).fetchone()[0]
        last_id = db.execute("SELECT coalesce(max(id), 0) FROM events").fetchone()[0]
        try:
            events, cursor = poll(cursor)
            with transaction(db, write=True):
                before = db.total_changes
                store.upsert_events(db, events)
                inserted = db.total_changes > before
                db.execute(
                    """
                    UPDATE source_state SET cursor = ?, last_polled_at = ?, last_success_at = ?,
                        status = 'ok', error = NULL WHERE name = ?
                    """,
                    (cursor, started, utc_timestamp(datetime.now(UTC)), source),
                )
            # Polls resend stored events (GitHub's ci_completed rows every poll):
            # wake the waiters only when this poll stored a new one.
            if inserted:
                store.changed()
        except NotConfigured:
            with transaction(db, write=True):
                db.execute(
                    "UPDATE source_state SET last_polled_at = ?, status = 'not_configured', error = NULL WHERE name = ?",
                    (started, source),
                )
            return None
        except Exception as exc:  # noqa: BLE001 - isolate source callbacks
            error = str(exc) if isinstance(exc, SafeError) else f"{source} poll failed"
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
        detail.warm(list(events.values()))
    except Exception:  # warming is best effort; the poll already succeeded
        logging.getLogger("nm_core.activity.runner").exception(
            "activity detail warm failed"
        )


def poll_github() -> None:
    _poll_and_warm("github", github.poll)


# A webhook wake runs the source's poll this long after the first wake, so a burst
# of deliveries (a matrix of finished CI runs, one Linear edit's several hooks) is
# one poll.
WAKE_SECONDS = {"github": 5.0, "linear": 2.0}
_woken: set[str] = set()
_woken_guard = threading.Lock()


def wake(source: str) -> None:
    """Run the source's poll soon on its own thread, debounced. A wake while that
    poll runs schedules one more run (polls of a source never overlap)."""
    with _woken_guard:
        if source in _woken:
            return
        _woken.add(source)
    timer = threading.Timer(WAKE_SECONDS[source], _run_woken, (source,))
    timer.daemon = True
    timer.start()


def _run_woken(source: str) -> None:
    with _woken_guard:
        _woken.discard(source)
    try:
        _WAKES[source]()
    except Exception as exc:  # noqa: BLE001 - the cron run records the failure too
        message = str(exc) if isinstance(exc, SafeError) else f"{source} poll failed"
        _LOG.warning("woken poll: %s", message)


def poll_neenmachine() -> None:
    """Every minute: service health, deploys, run failures, disk, and the stored
    doctor and backup results (a few loopback reads; doctor itself runs hourly in
    the dashboard)."""
    run_poll("neenmachine", neenmachine.poll)


def prune_artifacts() -> None:
    """Every 5 minutes: one artifacts request per stored upload event."""
    # Pruning deletes upload events: never beside the artifacts feed's own poll.
    with _lock(feed_source("artifacts")):
        neenmachine.prune_artifacts()


def poll_linear() -> None:
    _poll_and_warm("linear", linear.poll)


_WAKES = {"github": poll_github, "linear": poll_linear}


def feed_source(name: str) -> str:
    """The source_state row of one local feed (its events keep source neenmachine)."""
    return f"neenmachine:{name}"


def initialize_feeds() -> None:
    """Give each local feed its own cursor row, once: a new row takes the feed's
    cursor from the combined neenmachine cursor, so nothing repeats or is skipped."""
    with closing(connect("activity")) as db, transaction(db, write=True):
        row = db.execute(
            "SELECT cursor FROM source_state WHERE name = 'neenmachine'"
        ).fetchone()
        combined = json.loads(row[0]) if row and row[0] else {}
        for name, (_, key) in neenmachine.FEEDS.items():
            cursor = combined.get(key) if key else None
            db.execute(
                "INSERT INTO source_state (name, cursor, status) VALUES (?, ?, 'never')"
                " ON CONFLICT(name) DO NOTHING",
                (feed_source(name), None if cursor is None else str(cursor)),
            )


def _poll_feed(source: str, poll, failing: set[str]) -> None:
    try:
        run_poll(source, poll)
    except Exception as exc:  # noqa: BLE001 - one feed never stops the others
        # The row records every failure; log only the change, not every 5 s.
        if source not in failing:
            failing.add(source)
            message = str(exc) if isinstance(exc, SafeError) else f"{source} failed"
            _LOG.warning("%s", message)
        return
    if source in failing:
        failing.discard(source)
        _LOG.info("%s recovered", source)


def _run_feeds(stop: threading.Event) -> None:
    failing: set[str] = set()
    due = time.monotonic()
    while not stop.is_set():
        for name, (poll, _) in neenmachine.FEEDS.items():
            if stop.is_set():
                return
            _poll_feed(feed_source(name), poll, failing)
        due = max(due + FEED_SECONDS, time.monotonic())
        stop.wait(due - time.monotonic())


def start_feeds() -> Callable[[], None]:
    """Read the local feeds every FEED_SECONDS on one thread; returns its stop,
    which waits up to STOP_SECONDS for the running poll to finish."""
    stop = threading.Event()
    thread = threading.Thread(
        target=_run_feeds, args=(stop,), name="activity-feeds", daemon=True
    )
    thread.start()

    def close() -> None:
        stop.set()
        thread.join(STOP_SECONDS)
        if thread.is_alive():  # a daemon: it ends with the process
            _LOG.warning("activity feeds did not stop within %ss", STOP_SECONDS)

    return close
