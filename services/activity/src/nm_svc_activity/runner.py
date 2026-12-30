import json
import logging
import threading
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime

from nm_core import accounts
from nm_core.db import connect, transaction
from nm_core.errors import SafeError

from . import calendar, detail, github, gmail, linear, neenmachine, slack, store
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
# Failed reads in a row before a local feed's row shows `failed`: a busy service
# answers late now and then, and one late answer is no outage.
FEED_FAILURES = 3
STOP_SECONDS = 10.0  # shutdown waits this long for the running feed polls
_LOG = logging.getLogger("nm_core.activity.runner")
# One lock per source_state row: a poll reads, then rewrites the row's cursor.
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock(source: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(source, threading.Lock())


def run_poll(
    source: str,
    poll: Callable[[str | None], tuple[list[Event], str | None]],
    *,
    record_failure: bool = True,
) -> list[dict] | None:
    """Store one poll's events and return the ones it added, newest stored first (bounded).

    Returns None when the source is not configured. Polls of one source never overlap.
    A failure raises; without `record_failure` the row keeps its status and error.
    """
    with _lock(source):
        return _run_poll(source, poll, record_failure)


def _run_poll(
    source: str,
    poll: Callable[[str | None], tuple[list[Event], str | None]],
    record_failure: bool,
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
                if record_failure:
                    db.execute(
                        "UPDATE source_state SET last_polled_at = ?, status = 'failed', error = ? WHERE name = ?",
                        (started, error, source),
                    )
                else:
                    db.execute(
                        "UPDATE source_state SET last_polled_at = ? WHERE name = ?",
                        (started, source),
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
# of deliveries (a matrix of finished CI runs, a busy minute of CI, one Linear
# edit's several hooks) is one poll.
WAKE_SECONDS = {"github": 60.0, "linear": 2.0}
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


def poll_slack() -> None:
    """The backstop: the Events API stores each message as it comes."""
    run_poll("slack", slack.poll)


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


def _run_feed(source: str, poll, stop: threading.Event) -> None:
    """Read one local feed every FEED_SECONDS (start to start) until `stop`. Each
    feed has its own thread, so a slow one never delays the others. The row shows
    `failed` from the FEED_FAILURES-th failed read in a row; the log shows only
    the change, not every 5 s."""
    failures = 0
    due = time.monotonic()
    while not stop.is_set():
        try:
            run_poll(source, poll, record_failure=failures + 1 >= FEED_FAILURES)
        except Exception as exc:  # noqa: BLE001 - a feed thread never ends on a failure
            failures += 1
            if failures == FEED_FAILURES:
                message = str(exc) if isinstance(exc, SafeError) else f"{source} failed"
                _LOG.warning("%s", message)
        else:
            if failures >= FEED_FAILURES:
                _LOG.info("%s recovered", source)
            failures = 0
        due = max(due + FEED_SECONDS, time.monotonic())
        stop.wait(due - time.monotonic())


def start_feeds() -> Callable[[], None]:
    """Read each local feed on its own thread; returns their stop, which waits up
    to STOP_SECONDS in all for the running polls to finish."""
    stop = threading.Event()
    threads = [
        threading.Thread(
            target=_run_feed,
            args=(feed_source(name), poll, stop),
            name=f"activity-feed-{name}",
            daemon=True,
        )
        for name, (poll, _) in neenmachine.FEEDS.items()
    ]
    for thread in threads:
        thread.start()

    def close() -> None:
        stop.set()
        deadline = time.monotonic() + STOP_SECONDS
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        if any(
            thread.is_alive() for thread in threads
        ):  # daemons: end with the process
            _LOG.warning("activity feeds did not stop within %ss", STOP_SECONDS)

    return close


# Google (NM-305 S13): one thread reads every connected Google account. Gmail push
# needs Pub/Sub, so Gmail is read every 15 s; Calendar is read when a channel
# notification wakes the loop (debounced), with a backstop every 5 minutes while
# push works and every 60 s while Google refuses the push address. Calendars whose
# own watch Google refuses (`poll_only`) are read every 60 s either way.
GMAIL_SECONDS = 15.0
CALENDAR_PUSH_SECONDS = 300.0
CALENDAR_POLL_SECONDS = 60.0
STARTING_SECONDS = 60.0
CHANNELS_SECONDS = 60.0
DEBOUNCE_SECONDS = 1.0
_GOOGLE_SOURCES = (gmail.SOURCE, calendar.SOURCE)


@dataclass(frozen=True)
class _Account:
    email: str
    connection: str  # the id: logs name it, never the email
    pushed: bool  # push works for the account
    poll_only: frozenset[str]


def _account(item: dict) -> _Account | None:
    if (
        item.get("provider") != "google"
        or item.get("status") != "connected"
        or not isinstance(item.get("account"), str)
    ):
        return None
    push = item.get("push") or {}
    poll_only = push.get("poll_only") or []
    return _Account(
        item["account"],
        str(item["id"]),
        push.get("state") == "ok",
        frozenset(cal for cal in poll_only if isinstance(cal, str)),
    )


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

    def _accounts(self) -> list[_Account] | None:
        try:
            listed = accounts.connections(gmail.CLIENT)["connections"]
            found = [_account(item) for item in listed]
        except accounts.AccountsError, KeyError, TypeError, AttributeError:
            return None
        return [item for item in found if item]

    def _poll(self, row: str, label: str, poll) -> bool:
        """`label` names the read in logs (kind and connection id, never the email)."""
        _ensure_source_row(row)
        try:
            run_poll(row, poll)
        except Exception:  # noqa: BLE001 - one account never stops the others
            if row not in self._failing:
                self._failing.add(row)
                _LOG.warning("google %s read failed", label)
            return False
        if row in self._failing:
            self._failing.discard(row)
            _LOG.info("google %s read recovered", label)
        return True

    def tick(self, due: dict[tuple[str, str], float], now: float) -> None:
        """One pass: whatever is due, plus every woken calendar."""
        with self._guard:
            pending, self._pending = self._pending, {}
        listed = self._accounts()
        if not listed:
            status = "not_configured" if listed == [] else "failed"
            error = None if listed == [] else "accounts broker unavailable"
            for source in _GOOGLE_SOURCES:
                _mark(source, status, error)
            return
        results: dict[str, list[bool]] = {source: [] for source in _GOOGLE_SOURCES}
        for account in listed:
            self._read(account, pending.get(account.email), due, now, results)
        for source, outcomes in results.items():
            if outcomes:
                ok = all(outcomes)
                _mark(
                    source,
                    "ok" if ok else "failed",
                    None if ok else f"{source} read failed",
                )

    def _read(
        self,
        account: _Account,
        woken: set[str] | None,
        due: dict[tuple[str, str], float],
        now: float,
        results: dict[str, list[bool]],
    ) -> None:
        email, label = account.email, account.connection
        if now >= due.get(("gmail", email), 0):
            due[("gmail", email)] = now + GMAIL_SECONDS
            results[gmail.SOURCE].append(
                self._poll(f"email:{email}", f"gmail {label}", gmail.poll(email))
            )
        read, calendars = _calendars_due(account, woken, due, now)
        if read:
            results[calendar.SOURCE].append(
                self._poll(
                    f"calendar:{email}",
                    f"calendar {label}",
                    calendar.sync(email, calendars),
                )
            )
            if woken and calendar.LIST in woken:
                self._reconcile(email)
        if now >= due.get(("starting", email), 0):
            due[("starting", email)] = now + STARTING_SECONDS
            self._poll(
                f"calendar:{email}:starting",
                f"calendar starting {label}",
                calendar.starting(email),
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


def _calendars_due(
    account: _Account,
    woken: set[str] | None,
    due: dict[tuple[str, str], float],
    now: float,
) -> tuple[bool, set[str] | None]:
    """Whether to read the account's calendars now, and which (None: all): every
    calendar at the backstop, the poll-only ones every 60 s, and the woken ones."""
    email = account.email
    if now >= due.get(("calendar", email), 0):
        period = CALENDAR_PUSH_SECONDS if account.pushed else CALENDAR_POLL_SECONDS
        due[("calendar", email)] = now + period
        due[("poll_only", email)] = now + CALENDAR_POLL_SECONDS
        return True, None
    targets = set(woken or ())
    poll_only_due = now >= due.get(("poll_only", email), 0)
    if account.pushed and account.poll_only and poll_only_due:
        due[("poll_only", email)] = now + CALENDAR_POLL_SECONDS
        targets |= account.poll_only
    return bool(targets), targets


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
