import json
import logging
import threading
import time
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from nm_core import accounts
from nm_core.db import connect, transaction
from nm_core.errors import SafeError

from . import calendar, detail, github, gmail, linear, neenmachine, store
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
        detail.warm(list(events.values()), _REPO_ROOT)
    except Exception:  # warming is best effort; the poll already succeeded
        logging.getLogger("nm_core.activity.runner").exception(
            "activity detail warm failed"
        )


def poll_github() -> None:
    _poll_and_warm("github", github.poll)


def poll_neenmachine() -> None:
    run_poll("neenmachine", neenmachine.poll)
    # Pruning deletes upload events: never beside the artifacts feed's own poll.
    with _lock(feed_source("artifacts")):
        neenmachine.prune_artifacts()


def poll_linear() -> None:
    _poll_and_warm("linear", linear.poll)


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


# Google (NM-305 S13): one thread reads every connected Google account. Gmail push
# needs Pub/Sub, so Gmail is read every 15 s; Calendar is read when a channel
# notification wakes the loop (debounced), with a backstop every 5 minutes while
# push works and every 60 s while Google refuses the push address.
GMAIL_SECONDS = 15.0
CALENDAR_PUSH_SECONDS = 300.0
CALENDAR_POLL_SECONDS = 60.0
STARTING_SECONDS = 60.0
CHANNELS_SECONDS = 60.0
DEBOUNCE_SECONDS = 1.0
_GOOGLE_SOURCES = (gmail.SOURCE, calendar.SOURCE)


def _ensure_source_row(name: str) -> None:
    with closing(connect("activity")) as db, transaction(db, write=True):
        db.execute(
            "INSERT INTO source_state (name, status) VALUES (?, 'never')"
            " ON CONFLICT(name) DO NOTHING",
            (name,),
        )


def _mark(source: str, status: str, error: str | None) -> None:
    """The source's own row: the summary of its per-account rows."""
    stamp = utc_timestamp(datetime.now(UTC))
    with closing(connect("activity")) as db, transaction(db, write=True):
        db.execute(
            "UPDATE source_state SET status = ?, error = ?, last_polled_at = ?,"
            " last_success_at = CASE WHEN ? = 'ok' THEN ? ELSE last_success_at END"
            " WHERE name = ?",
            (status, error, stamp, status, stamp, source),
        )


class GoogleLoop:
    """The Google read loop; `channels` checks the webhook route's notifications."""

    def __init__(self) -> None:
        self.wakeup = threading.Event()
        self.channels = calendar.Channels(self.wake, self.refresh_channels)
        self._pending: dict[str, set[str]] = {}
        self._guard = threading.Lock()
        self._refresh = True
        self._failing: set[str] = set()

    def wake(self, account: str, calendar_id: str) -> None:
        """A verified notification: read that calendar soon (`""`: the list)."""
        with self._guard:
            self._pending.setdefault(account, set()).add(calendar_id)
        self.wakeup.set()

    def refresh_channels(self) -> None:
        self._refresh = True
        self.wakeup.set()

    def _load_channels(self) -> None:
        try:
            payload = accounts.request(
                "GET", "/v1/webhook-secrets/google", gmail.CLIENT
            )
            rows = payload["secrets"]
            if not isinstance(rows, list):
                raise TypeError
        except accounts.AccountsError, KeyError, TypeError:
            return  # keep the channels it has; the next refresh tries again
        self.channels.replace(rows)

    def _accounts(self) -> list[tuple[str, str | None]] | None:
        try:
            listed = accounts.connections(gmail.CLIENT)["connections"]
            return [
                (item["account"], (item.get("push") or {}).get("state"))
                for item in listed
                if item.get("provider") == "google"
                and item.get("status") == "connected"
                and isinstance(item.get("account"), str)
            ]
        except accounts.AccountsError, KeyError, TypeError, AttributeError:
            return None

    def _poll(self, row: str, poll) -> bool:
        _ensure_source_row(row)
        try:
            run_poll(row, poll)
        except Exception as exc:  # noqa: BLE001 - one account never stops the others
            if row not in self._failing:
                self._failing.add(row)
                message = str(exc) if isinstance(exc, SafeError) else f"{row} failed"
                _LOG.warning("google read failed: %s", message)
            return False
        if row in self._failing:
            self._failing.discard(row)
            _LOG.info("google read recovered")
        return True

    def tick(self, due: dict[tuple[str, str], float], now: float) -> None:
        """One pass: whatever is due, plus every woken calendar."""
        with self._guard:
            pending, self._pending = self._pending, {}
        listed = self._accounts()
        if listed is None:
            for source in _GOOGLE_SOURCES:
                _mark(source, "failed", "accounts broker unavailable")
            return
        if not listed:
            for source in _GOOGLE_SOURCES:
                _mark(source, "not_configured", None)
            return
        results: dict[str, list[bool]] = {source: [] for source in _GOOGLE_SOURCES}
        for account, push in listed:
            if now >= due.get(("gmail", account), 0):
                due[("gmail", account)] = now + GMAIL_SECONDS
                results[gmail.SOURCE].append(
                    self._poll(f"email:{account}", gmail.poll(account))
                )
            woken = pending.get(account)
            backstop = now >= due.get(("calendar", account), 0)
            if backstop or woken:
                if backstop:
                    period = (
                        CALENDAR_PUSH_SECONDS if push == "ok" else CALENDAR_POLL_SECONDS
                    )
                    due[("calendar", account)] = now + period
                calendars = None if backstop else woken
                results[calendar.SOURCE].append(
                    self._poll(f"calendar:{account}", calendar.sync(account, calendars))
                )
                if woken and calendar.LIST in woken:
                    self._reconcile(account)
            if now >= due.get(("starting", account), 0):
                due[("starting", account)] = now + STARTING_SECONDS
                self._poll(f"calendar:{account}:starting", calendar.starting(account))
        for source, outcomes in results.items():
            if outcomes:
                ok = all(outcomes)
                _mark(
                    source,
                    "ok" if ok else "failed",
                    None if ok else f"{source} read failed",
                )

    def _reconcile(self, account: str) -> None:
        """The calendar list changed: accounts makes the channels of new calendars."""
        try:
            accounts.request(
                "POST", "/v1/reconcile/google", gmail.CLIENT, {"account": account}
            )
        except accounts.AccountsError:
            pass

    def run(self, stop: threading.Event) -> None:
        due: dict[tuple[str, str], float] = {}
        next_channels = 0.0
        while not stop.is_set():
            now = time.monotonic()
            if self._refresh or now >= next_channels:
                self._refresh = False
                next_channels = now + CHANNELS_SECONDS
                self._load_channels()
            self.tick(due, now)
            wait = min([next_channels, *due.values()], default=now + GMAIL_SECONDS)
            if self.wakeup.wait(max(0.05, wait - time.monotonic())):
                self.wakeup.clear()
                stop.wait(DEBOUNCE_SECONDS)  # a burst of notifications: one read


GOOGLE = GoogleLoop()


def start_google() -> Callable[[], None]:
    """Run the Google loop on its own thread; returns its stop."""
    stop = threading.Event()
    thread = threading.Thread(
        target=GOOGLE.run, args=(stop,), name="activity-google", daemon=True
    )
    thread.start()

    def close() -> None:
        stop.set()
        GOOGLE.wakeup.set()
        thread.join(STOP_SECONDS)
        if thread.is_alive():
            _LOG.warning("activity google loop did not stop within %ss", STOP_SECONDS)

    return close
