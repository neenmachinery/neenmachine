"""Google Calendar (NM-305 S13): push wake-ups and `syncToken` reads.

accounts makes the channels (`calendarList.watch` and one `events.watch` per
calendar), each with a random token, and hands activity one row per channel from
`GET /v1/webhook-secrets/google`. A notification on `/webhooks/google` is checked
before its body is read: the channel id must be known (else 404), the
`X-Goog-Channel-Token` must equal that channel's token (constant-time, else 401),
and `X-Goog-Message-Number` must exceed the last one seen for the channel (else it
is a replay: answered 200, nothing runs). A verified notification only wakes the
Google loop, which reads that calendar's changes with its `syncToken` (Calendar
changes are consistent, so the wake-up and the backstop store the same ids).

A calendar without a sync token yet is read once to the end for its token and
stores nothing (old events are not news); a token Google expired (410) does the
same. `event_starting` rows come from a local check every minute.
"""

from __future__ import annotations

import hmac
import json
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from nm_core import accounts
from nm_core.errors import SafeError
from nm_core.google_api import CALENDAR, calendar_ids, call
from nm_core.redaction import redact_secrets
from nm_core.webhook_listener import Route

from .model import Event, utc_timestamp

SOURCE = "calendar"
CLIENT = "activity"
PATH = "/webhooks/google"
LIST = ""  # the calendar id of the calendar list channel
MAX_BODY = 64 * 1024
STARTING_WINDOW = timedelta(minutes=10)
REFRESH_SECONDS = 5.0  # an unknown channel asks for a refresh at most this often
_HEADERS = (
    "x-goog-channel-id",
    "x-goog-channel-token",
    "x-goog-message-number",
    "x-goog-resource-state",
)


class CalendarRefused(SafeError):
    def __init__(self) -> None:
        super().__init__("google calendar refused the request")


def _token(account: str) -> str:
    return accounts.token(CLIENT, "google", "read", account=account).access_token


def _get(token: str, path: str, query: dict) -> tuple[int, dict]:
    status, payload = call("GET", f"{CALENDAR}{path}", token=token, query=query)
    if status == 401:
        accounts.forget(CLIENT, "google")
        raise CalendarRefused()
    return status, payload


def _when(value) -> str | None:
    if not isinstance(value, dict):
        return None
    when = value.get("dateTime") or value.get("date")
    return when if isinstance(when, str) else None


def _event(account: str, calendar: str, item: dict) -> Event | None:
    event_id, updated = item.get("id"), item.get("updated")
    if not isinstance(event_id, str) or not isinstance(updated, str):
        return None
    try:
        occurred = utc_timestamp(datetime.fromisoformat(updated))
    except ValueError:
        return None
    status = item.get("status") if isinstance(item.get("status"), str) else None
    summary = redact_secrets(item.get("summary") or "")[:300]
    title = summary or "(no title)"
    if status == "cancelled":
        title = f"cancelled: {title}"
    organizer = item.get("organizer") or item.get("creator") or {}
    link = item.get("htmlLink")
    return Event(
        SOURCE,
        "event_changed",
        title,
        link if isinstance(link, str) and link.startswith("https://") else None,
        account,
        organizer.get("email") if isinstance(organizer, dict) else None,
        occurred,
        f"gcal:{account}:{calendar}:{event_id}:{updated}",
        {
            "account": account,
            "calendar": calendar,
            "event_id": event_id,
            "status": status,
            "summary": summary,
            "start": _when(item.get("start")),
            "end": _when(item.get("end")),
        },
    )


def _changes(account: str, calendar: str, payload: dict) -> list[Event]:
    items = payload.get("items") or []
    found = (
        _event(account, calendar, item) for item in items if isinstance(item, dict)
    )
    return [event for event in found if event]


def _sync_calendar(
    token: str, account: str, calendar: str, sync_token: str | None
) -> tuple[list[Event], str | None] | None:
    """Changes since `sync_token` and the next token; without one, only the token.
    None when Google refuses this calendar's read: its token stays for the next."""
    events: list[Event] = []
    query: dict = {"maxResults": 250 if sync_token else 2500}
    if sync_token:
        query["syncToken"] = sync_token
    path = f"/calendars/{quote(calendar, safe='')}/events"
    while True:
        status, payload = _get(token, path, query)
        if status == 410:  # the token expired: read again for a new one
            return _sync_calendar(token, account, calendar, None)
        if status == 404:
            return [], None  # the calendar is gone or no longer shared
        if status != 200:
            return None
        if sync_token:
            events += _changes(account, calendar, payload)
        page = payload.get("nextPageToken")
        if isinstance(page, str) and page:
            query["pageToken"] = page
            continue
        next_token = payload.get("nextSyncToken")
        return events, next_token if isinstance(next_token, str) else None


def _targets(
    token: str, tokens: dict, calendars: set[str] | None
) -> tuple[set[str], dict]:
    """The calendars to read and the tokens kept: a list change (or None) reads
    every listed calendar and forgets the tokens of calendars no longer listed."""
    if calendars is not None and LIST not in calendars:
        return calendars, tokens
    listed = calendar_ids(token)
    if listed is None:
        raise CalendarRefused()
    return set(listed), {cal: tokens[cal] for cal in listed if cal in tokens}


def sync(
    account: str, calendars: set[str] | None
) -> Callable[[str | None], tuple[list[Event], str | None]]:
    """The read of some calendars (all when None); the cursor is a JSON object of
    calendar id -> sync token. One calendar Google refuses is skipped, not the
    account."""

    def run(cursor: str | None) -> tuple[list[Event], str | None]:
        token = _token(account)
        targets, tokens = _targets(
            token, json.loads(cursor) if cursor else {}, calendars
        )
        events: list[Event] = []
        for calendar in sorted(targets):
            result = _sync_calendar(token, account, calendar, tokens.get(calendar))
            if result is None:
                continue
            found, next_token = result
            events += found
            if next_token:
                tokens[calendar] = next_token
            else:
                tokens.pop(calendar, None)
        return events, json.dumps(tokens, sort_keys=True)

    return run


def starting(account: str) -> Callable[[str | None], tuple[list[Event], str | None]]:
    """Timed events that start within the next 10 minutes (one row per start)."""

    def run(cursor: str | None) -> tuple[list[Event], str | None]:
        token = _token(account)
        listed = calendar_ids(token)
        if listed is None:
            raise CalendarRefused()
        now = datetime.now(UTC)
        events: list[Event] = []
        for calendar in listed:
            status, payload = _get(
                token,
                f"/calendars/{quote(calendar, safe='')}/events",
                {
                    "timeMin": utc_timestamp(now),
                    "timeMax": utc_timestamp(now + STARTING_WINDOW),
                    "singleEvents": "true",
                    "orderBy": "startTime",
                    "maxResults": 50,
                },
            )
            if status != 200:
                continue
            for item in payload.get("items") or []:
                start = (
                    (item.get("start") or {}).get("dateTime")
                    if isinstance(item, dict)
                    else None
                )
                event_id = item.get("id") if isinstance(item, dict) else None
                if not isinstance(start, str) or not isinstance(event_id, str):
                    continue  # all-day events have a date, not a start time
                if item.get("status") == "cancelled":
                    continue
                try:
                    begins = datetime.fromisoformat(start)
                except ValueError:
                    continue
                if not now < begins <= now + STARTING_WINDOW:
                    continue
                summary = redact_secrets(item.get("summary") or "")[:300]
                events.append(
                    Event(
                        SOURCE,
                        "event_starting",
                        summary or "(no title)",
                        item.get("htmlLink")
                        if str(item.get("htmlLink", "")).startswith("https://")
                        else None,
                        account,
                        None,
                        utc_timestamp(now),
                        f"gcal:{account}:{calendar}:{event_id}:starting:{start}",
                        {
                            "account": account,
                            "calendar": calendar,
                            "event_id": event_id,
                            "summary": summary,
                            "start": start,
                        },
                    )
                )
        return events, cursor

    return run


class Channels:
    """The live channel tokens, by channel id, and the last message number seen.

    Checks run on the listener's event loop; `replace` runs on the Google loop's
    thread and swaps the whole map at once.
    """

    def __init__(self, wake: Callable[[str, str], None], refresh: Callable[[], None]):
        self._wake = wake
        self._refresh = refresh
        self._by_id: dict[str, dict] = {}
        self._numbers: dict[str, int] = {}
        self._asked = 0.0
        self._lock = threading.Lock()
        self.last_verified_at: str | None = None

    @property
    def secret(self) -> str:
        """`set` once a live channel token is known (the listener status)."""
        return "set" if self._by_id else "unset"

    def replace(self, rows: list[dict]) -> None:
        channels = {
            row["channel"]: row
            for row in rows
            if isinstance(row, dict)
            and isinstance(row.get("channel"), str)
            and isinstance(row.get("current"), str)
            and isinstance(row.get("account"), str)
            and isinstance(row.get("calendar"), str)
        }
        with self._lock:
            self._by_id = channels
            self._numbers = {
                channel: number
                for channel, number in self._numbers.items()
                if channel in channels
            }

    def check_head(self, headers) -> bool | str:
        values = [headers.get(name) for name in _HEADERS]
        if not all(value and len(value) <= 256 for value in values):
            return "unauthorized"
        channel, token, number, _ = values
        if not (number.isascii() and number.isdecimal() and len(number) <= 18):
            return "bad_request"
        with self._lock:
            row = self._by_id.get(channel)
            if row is None:
                if not self._by_id:
                    # No channel exists yet: the path has no secret to check.
                    return "unauthorized"
                if time.monotonic() - self._asked > REFRESH_SECONDS:
                    self._asked = time.monotonic()
                    self._refresh()
                return "not_found"
            if not hmac.compare_digest(token.encode(), row["current"].encode()):
                return "unauthorized"
            if int(number) <= self._numbers.get(channel, 0):
                return "replayed"
            self._numbers[channel] = int(number)
        self.last_verified_at = utc_timestamp(datetime.now(UTC))
        return True

    async def handle(self, headers, _body: bytes) -> str:
        if headers.get("x-goog-resource-state") == "sync":
            return "ignored"  # the channel's first message: nothing changed yet
        row = self._by_id.get(headers["x-goog-channel-id"])
        if row is None:
            return "ignored"
        self._wake(row["account"], row["calendar"])
        return "accepted"

    def route(self) -> Route:
        return Route(
            PATH,
            MAX_BODY,
            lambda _headers, _body: True,  # the head check verified the channel
            self.handle,
            check_head=self.check_head,
            single_headers=frozenset(_HEADERS),
        )
