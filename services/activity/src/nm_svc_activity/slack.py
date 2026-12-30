"""Slack (NM-305 S12): signed Events API deliveries and a backstop poll, every workspace.

Ingress (`/webhooks/slack` on the activity listener): `X-Slack-Signature` is
`v0=` + hex HMAC-SHA256 over `v0:<X-Slack-Request-Timestamp>:<raw body>` with a
workspace app's signing secret (each app's current one, and its previous one for
24 h after the app was replaced), from the accounts broker, compared in constant
time before the body is decoded; the timestamp must be within 300 s. Only then is
the body read: `url_verification` gets its challenge back (Slack checks the URL
when accounts adds it), and an `event_callback` must name the app whose secret
matched. Its `event_id` receipt and its rows commit in one transaction, so Slack's
retries (`X-Slack-Retry-Num`) are no-ops and a 500 before the commit lets the retry
do the work. The mapping is local (names come from caches the poll fills), so the
answer goes out well within Slack's 3 s.

Rows (design 7, everything, no filter): `message` (new, edited `message_changed`,
deleted `message_deleted`) with id `slack:<team>:<channel>:<ts>[:<subtype>:<event_ts>]`
and `reaction` with id `slack:<team>:reaction:<event_id>`. Titles pass through
`redact_secrets`. The backstop poll (5 min) reads `conversations.history` of each
conversation the operator is in from the last seen ts, with the same ids, so a
message seen by both is stored once.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlencode

from nm_core import accounts
from nm_core.redaction import redact_secrets
from nm_core.webhook_listener import Answer, Headers, Route

from . import store
from .model import Event, NotConfigured, utc_timestamp

PATH = "/webhooks/slack"
MAX_BODY = 256 * 1024
WINDOW_SECONDS = 300
HEADERS = frozenset({"x-slack-signature", "x-slack-request-timestamp"})
REFRESH_SECONDS = 60.0  # secrets are read again this often while deliveries come
STALE_SECONDS = 1.0  # and at most this often after a signature that matched none
TITLE_CHARS = 500
SOURCE = "slack"
_CLIENT = "activity"
_SIGNATURE = re.compile(r"v0=[0-9a-f]{64}")
_STAMP = re.compile(r"[0-9]{1,12}")
_EVENT_ID = re.compile(r"Ev[A-Za-z0-9]{4,64}")
_ID = re.compile(r"[A-Z0-9]{2,32}")
_TS = re.compile(r"[0-9]{1,12}\.[0-9]{1,9}")
_LOG = logging.getLogger("nm_core.activity.slack")


@dataclass(frozen=True)
class Workspace:
    """One connected (or app-ready) workspace: its app, secrets, and labels."""

    team: str
    app_id: str
    secrets: tuple[bytes, ...] = field(repr=False)
    user_id: str | None = None
    domain: str | None = None
    name: str | None = None


# --- names: filled by the poll, read by the mapping (never an API call on the
# response path) ---------------------------------------------------------------

_names_lock = threading.Lock()
_channels: dict[
    tuple[str, str], tuple[str | None, str]
] = {}  # (team, id) -> name, type
_users: dict[tuple[str, str], str] = {}  # (team, id) -> display name
_MAX_NAMES = 200_000


def _remember_channel(team: str, channel: str, name: str | None, kind: str) -> None:
    with _names_lock:
        if len(_channels) < _MAX_NAMES or (team, channel) in _channels:
            _channels[(team, channel)] = (name, kind)


def _remember_user(team: str, user: str, name: str) -> None:
    with _names_lock:
        if len(_users) < _MAX_NAMES or (team, user) in _users:
            _users[(team, user)] = name


def _channel(team: str, channel: str) -> tuple[str | None, str | None]:
    with _names_lock:
        return _channels.get((team, channel), (None, None))


def _user(team: str, user: str | None) -> str | None:
    if user is None:
        return None
    with _names_lock:
        return _users.get((team, user), user)


# --- mapping -----------------------------------------------------------------


def _occurred(ts: str) -> str:
    return utc_timestamp(datetime.fromtimestamp(float(ts), UTC))


def _permalink(ws: Workspace, channel: str, ts: str, thread_ts: str | None):
    if not ws.domain:
        return None
    url = f"https://{ws.domain}.slack.com/archives/{channel}/p{ts.replace('.', '')}"
    if thread_ts and thread_ts != ts:
        url += "?" + urlencode({"thread_ts": thread_ts, "cid": channel})
    return url


def _title(text) -> str:
    text = redact_secrets(text if isinstance(text, str) else "")
    return text[:TITLE_CHARS] or "(no text)"


def _str(value, pattern: re.Pattern | None = None) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 256:
        return None
    if pattern is not None and not pattern.fullmatch(value):
        return None
    return value


def message(
    ws: Workspace,
    channel: str,
    channel_type: str | None,
    msg: dict,
    *,
    subtype: str | None = None,
    event_ts: str | None = None,
) -> Event | None:
    """One message row. `subtype` and `event_ts` name an edit or a delete, whose id
    adds them to the message's id; any other subtype stays on the message's id."""
    ts = _str(msg.get("ts"), _TS)
    if ts is None:
        return None
    subtype = subtype or _str(msg.get("subtype"))
    user = _str(msg.get("user")) or _str(msg.get("bot_id"))
    thread_ts = _str(msg.get("thread_ts"), _TS)
    text = msg.get("text") if isinstance(msg.get("text"), str) else ""
    name, known_type = _channel(ws.team, channel)
    channel_type = channel_type or known_type
    external = f"slack:{ws.team}:{channel}:{ts}"
    if event_ts is not None:
        external += f":{subtype}:{event_ts}"
    actor = _user(ws.team, user)
    return Event(
        SOURCE,
        "message",
        "(message deleted) " + _title(text)
        if subtype == "message_deleted"
        else _title(text),
        _permalink(ws, channel, ts, thread_ts),
        ws.name or ws.domain or ws.team,
        redact_secrets(actor) if actor else None,
        _occurred(event_ts or ts),
        external,
        {
            "team": ws.team,
            "channel": channel,
            "channel_type": channel_type,
            "channel_name": redact_secrets(name) if name else None,
            "ts": ts,
            "thread_ts": thread_ts,
            "user": user,
            "mention": bool(ws.user_id) and f"<@{ws.user_id}>" in text,
            "subtype": subtype,
            "from_me": bool(ws.user_id) and user == ws.user_id,
        },
    )


def map_event(ws: Workspace, event: dict, event_id: str) -> list[Event]:
    """The rows of one `event_callback` event; [] for events that only update names."""
    kind = event.get("type")
    if kind == "message":
        channel = _str(event.get("channel"), _ID)
        if channel is None:
            return []
        channel_type = _str(event.get("channel_type"))
        subtype = _str(event.get("subtype"))
        event_ts = _str(event.get("event_ts"), _TS) or _str(event.get("ts"), _TS)
        if subtype == "message_changed" and isinstance(event.get("message"), dict):
            found = message(
                ws,
                channel,
                channel_type,
                event["message"],
                subtype=subtype,
                event_ts=event_ts,
            )
        elif subtype == "message_deleted":
            previous = event.get("previous_message")
            previous = previous if isinstance(previous, dict) else {}
            found = message(
                ws,
                channel,
                channel_type,
                previous | {"ts": event.get("deleted_ts")},
                subtype=subtype,
                event_ts=event_ts,
            )
        else:
            found = message(ws, channel, channel_type, event)
        return [found] if found else []
    if kind in ("reaction_added", "reaction_removed"):
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        channel = _str(item.get("channel"), _ID)
        ts = _str(item.get("ts"), _TS)
        reaction = _str(event.get("reaction")) or "?"
        user = _str(event.get("user"))
        removed = kind == "reaction_removed"
        stamp = _str(event.get("event_ts"), _TS)
        actor = _user(ws.team, user)
        return [
            Event(
                SOURCE,
                "reaction",
                redact_secrets(f":{reaction}: {'removed' if removed else 'added'}"),
                _permalink(ws, channel, ts, None) if channel and ts else None,
                ws.name or ws.domain or ws.team,
                redact_secrets(actor) if actor else None,
                _occurred(stamp) if stamp else utc_timestamp(datetime.now(UTC)),
                f"slack:{ws.team}:reaction:{event_id}",
                {
                    "team": ws.team,
                    "channel": channel,
                    "ts": ts,
                    "reaction": reaction,
                    "user": user,
                    "removed": removed,
                },
            )
        ]
    if kind == "channel_created" and isinstance(event.get("channel"), dict):
        created = event["channel"]
        channel = _str(created.get("id"), _ID)
        if channel is not None:
            _remember_channel(ws.team, channel, _str(created.get("name")), "channel")
    return []


# --- the webhook route --------------------------------------------------------


def _fetch() -> list[Workspace]:
    """Each workspace app's signing secrets, with the connection's labels."""
    rows = accounts.request("GET", "/v1/webhook-secrets/slack", _CLIENT, timeout=3)
    listed = accounts.request("GET", "/v1/connections", _CLIENT, timeout=3)
    labels = {
        item.get("account_id"): item
        for item in listed.get("connections") or ()
        if isinstance(item, dict) and item.get("provider") == SOURCE
    }
    found = []
    for row in rows.get("secrets") or ():
        if not isinstance(row, dict):
            raise accounts.Unavailable("unavailable")
        values = tuple(
            row[name].encode()
            for name in ("current", "previous")
            if isinstance(row.get(name), str) and row[name]
        )
        team, app_id = _str(row.get("account"), _ID), _str(row.get("app_id"), _ID)
        if not values or team is None or app_id is None:
            continue
        identity = (labels.get(team) or {}).get("identity") or {}
        found.append(
            Workspace(
                team,
                app_id,
                values,
                _str(identity.get("user_id"), _ID),
                _str(identity.get("domain"), re.compile(r"[a-z0-9-]{1,63}")),
                _str(identity.get("team_name")),
            )
        )
    return found


class SlackRoute:
    """The Slack path: secrets (memory only), verify, and handle."""

    def __init__(
        self,
        *,
        fetch: Callable[[], list[Workspace]] = _fetch,
        clock: Callable[[], float] = time.time,
    ):
        self._fetch = fetch
        self._clock = clock
        self._workspaces: tuple[Workspace, ...] | None = None  # None: never read
        self._read_at = 0.0
        self._stale = False
        self._refreshing: asyncio.Task | None = None
        self.last_verified_at: str | None = None  # shown by /activity/api/webhooks

    def __repr__(self):
        return "SlackRoute(<redacted>)"

    @property
    def secret(self) -> str:
        """`unavailable` before the first read, `unset` with no app, else `set`."""
        if self._workspaces is None:
            return "unavailable"
        return "set" if self._workspaces else "unset"

    def route(self) -> Route:
        return Route(
            PATH,
            MAX_BODY,
            self._verify,
            self._handle,
            check_head=self._check_head,
            single_headers=HEADERS,
        )

    def refresh(self) -> None:
        """Read the workspaces from the broker; keep the last ones when it cannot."""
        self._read_at = time.monotonic()
        try:
            found = tuple(self._fetch())
        except accounts.AccountsError, KeyError, TypeError, AttributeError:
            return
        self._workspaces = found
        self._stale = False

    def _schedule_refresh(self) -> None:
        """Refresh off the loop when never read, old, or after a mismatch."""
        age = time.monotonic() - self._read_at
        due = (
            self._workspaces is None
            or age >= REFRESH_SECONDS
            or (self._stale and age >= STALE_SECONDS)
        )
        if not due or (self._refreshing is not None and not self._refreshing.done()):
            return
        try:
            self._refreshing = asyncio.get_running_loop().create_task(
                asyncio.to_thread(self.refresh)
            )
        except RuntimeError:  # no loop (a direct call): refresh here
            self.refresh()

    def _check_head(self, headers: Headers) -> bool | str:
        self._schedule_refresh()
        if self._workspaces is None:
            return "secret_unset"  # 503: accounts not read yet; Slack retries
        if not self._workspaces:
            self._stale = True  # a first app may have just been made: read again soon
            self._schedule_refresh()
            return "unauthorized"
        signature = headers.get("x-slack-signature", "")
        stamp = headers.get("x-slack-request-timestamp", "")
        if not (_SIGNATURE.fullmatch(signature) and _STAMP.fullmatch(stamp)):
            return "unauthorized"
        if abs(self._clock() - int(stamp)) > WINDOW_SECONDS:
            return "unauthorized"
        return True

    def _match(self, headers: Headers, body: bytes) -> Workspace | None:
        signature = headers["x-slack-signature"].removeprefix("v0=").encode()
        base = b"v0:" + headers["x-slack-request-timestamp"].encode() + b":" + body
        matched = None
        for ws in self._workspaces or ():
            for secret in ws.secrets:
                digest = hmac.new(secret, base, hashlib.sha256).hexdigest().encode()
                if hmac.compare_digest(digest, signature) and matched is None:
                    matched = ws
        return matched

    def _verify(self, headers: Headers, body: bytes) -> bool | str:
        if self._match(headers, body) is None:
            self._stale = True  # a new app's secret: read again soon
            self._schedule_refresh()
            return "unauthorized"
        return True

    async def _handle(self, headers: Headers, body: bytes) -> str | Answer:
        ws = self._match(headers, body)
        if ws is None:  # unreachable: verify passed on the same bytes
            return "unauthorized"
        self.last_verified_at = utc_timestamp(datetime.now(UTC))
        try:
            payload = json.loads(body)
        except ValueError, RecursionError:
            return "bad_request"
        if not isinstance(payload, dict):
            return "bad_request"
        if payload.get("type") == "url_verification":
            challenge = payload.get("challenge")
            return Answer(challenge) if isinstance(challenge, str) else "bad_request"
        if payload.get("type") != "event_callback":
            return "ignored"
        if payload.get("api_app_id") != ws.app_id:
            return "unauthorized"  # signed by one workspace's app, naming another
        event_id = _str(payload.get("event_id"), _EVENT_ID)
        event = payload.get("event")
        if event_id is None or not isinstance(event, dict):
            return "bad_request"
        try:
            events = map_event(ws, event, event_id)
        except ValueError, TypeError, OverflowError:
            return "bad_request"
        try:
            new = await asyncio.to_thread(
                store.record_delivery, f"slack:{event_id}", events
            )
        except Exception:  # noqa: BLE001 - a 500 leaves no receipt; Slack retries
            _LOG.error("slack webhook receipt failed")
            return "db_error"
        if not new:
            return "replayed"
        return "accepted" if events else "ignored"


ROUTE = SlackRoute()


# --- the backstop poll -----------------------------------------------------------

HISTORY_CALLS = 40  # per workspace and poll: Tier 3 is about 50 a minute
LIST_PAGES = 20
USERS_SECONDS = 3600.0
USERS_RETRY_SECONDS = 300.0
_users_due: dict[str, float] = {}  # team -> monotonic time the names are read again


class _RateLimited(Exception):
    pass


def _api(token: str, method: str, params: dict) -> dict:
    conn = HTTPSConnection("slack.com", timeout=15)
    try:
        conn.request(
            "POST",
            f"/api/{method}",
            urlencode(params),
            {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        with conn.getresponse() as response:
            status, body = response.status, response.read(4 * 1024 * 1024 + 1)
    finally:
        conn.close()
    if status == 429:
        raise _RateLimited
    if status != 200 or len(body) > 4 * 1024 * 1024:
        raise ValueError("Slack answered with an error")
    payload = json.loads(body)
    if not isinstance(payload, dict):
        raise TypeError("Slack answered with an error")
    if payload.get("ok") is not True:
        if payload.get("error") in ("invalid_auth", "token_expired", "token_revoked"):
            raise PermissionError
        if payload.get("error") == "ratelimited":
            raise _RateLimited
        raise ValueError("Slack answered with an error")
    return payload


def _pages(token: str, method: str, params: dict, key: str):
    cursor = None
    for _ in range(LIST_PAGES):
        page = _api(token, method, params | ({"cursor": cursor} if cursor else {}))
        yield from page.get(key) or ()
        cursor = (page.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            return


def _kind(conversation: dict) -> str:
    if conversation.get("is_im"):
        return "im"
    if conversation.get("is_mpim"):
        return "mpim"
    return "group" if conversation.get("is_private") else "channel"


def _workspaces() -> list[tuple[str, Workspace]]:
    """(account label, workspace) of every connected Slack workspace."""
    try:
        listed = accounts.connections(_CLIENT)["connections"]
    except accounts.AccountsError, KeyError, TypeError:
        raise RuntimeError("Slack accounts unavailable") from None
    found = []
    for item in listed:
        if item.get("provider") != SOURCE or item.get("status") != "connected":
            continue
        identity = item.get("identity") or {}
        found.append(
            (
                item["account"],
                Workspace(
                    item["account_id"],
                    identity.get("app_id") or "",
                    (),
                    identity.get("user_id"),
                    identity.get("domain"),
                    identity.get("team_name"),
                ),
            )
        )
    if not found:
        raise NotConfigured
    return found


def _refresh_users(token: str, team: str) -> None:
    """Remember display names at most once per `USERS_SECONDS`; a rate limit
    keeps the names read so far and tries again after `USERS_RETRY_SECONDS`."""
    now = time.monotonic()
    if now < _users_due.get(team, 0.0):
        return
    try:
        for user in _pages(token, "users.list", {"limit": 200}, "members"):
            profile = user.get("profile") or {}
            name = (
                profile.get("display_name") or user.get("real_name") or user.get("name")
            )
            if isinstance(user.get("id"), str) and isinstance(name, str) and name:
                _remember_user(team, user["id"], name)
    except _RateLimited:
        _users_due[team] = now + USERS_RETRY_SECONDS
        _LOG.info("Slack user list rate limited; names are read again later")
        return
    _users_due[team] = now + USERS_SECONDS


def _list_conversations(token: str, ws: Workspace) -> dict[str, str]:
    """Every conversation the user is in: channel id -> kind."""
    _refresh_users(token, ws.team)
    conversations = {}
    for conversation in _pages(
        token,
        "users.conversations",
        {"types": "public_channel,private_channel,mpim,im", "limit": 200},
        "channels",
    ):
        channel = _str(conversation.get("id"), _ID)
        if channel is None:
            continue
        kind = _kind(conversation)
        name = conversation.get("name") or _user(ws.team, conversation.get("user"))
        _remember_channel(ws.team, channel, name, kind)
        conversations[channel] = kind
    return conversations


def _read_history(
    token: str, ws: Workspace, conversations: dict[str, str], state: dict, now: str
) -> list[Event]:
    """New messages within the call budget, the conversations checked longest ago
    first, so each one is read within a few polls however many there are. `state`
    ({"seen": channel -> last ts, "checked": channel -> poll stamp}) is updated in
    place; a conversation the budget cuts off, or whose read Slack refuses (for
    example `channel_not_found`), keeps its last ts: no gap, and it goes to the
    back of the queue so it never blocks the others. Conversations the user left
    are dropped from both maps."""
    seen, checked = state["seen"], state["checked"]
    for stamps in (seen, checked):
        for channel in list(stamps):
            if channel not in conversations:
                del stamps[channel]
    events, calls = [], 0
    try:
        for channel in sorted(conversations, key=lambda c: (checked.get(c, ""), c)):
            if channel not in seen:
                seen[channel] = now  # first sight: from now on (the events API covers)
                checked[channel] = now
                continue
            if calls >= HISTORY_CALLS:
                break
            oldest, newest, cursor, done = seen[channel], seen[channel], None, False
            try:
                while calls < HISTORY_CALLS:
                    calls += 1
                    params = {"channel": channel, "oldest": oldest, "limit": 200}
                    page = _api(
                        token,
                        "conversations.history",
                        params | ({"cursor": cursor} if cursor else {}),
                    )
                    for msg in page.get("messages") or ():
                        found = message(ws, channel, conversations[channel], msg)
                        if found is not None:
                            events.append(found)
                            newest = max(newest, found.extra["ts"], key=float)
                    cursor = (page.get("response_metadata") or {}).get("next_cursor")
                    if not page.get("has_more") or not cursor:
                        done = True
                        break
            except (ValueError, TypeError) as exc:
                _LOG.info(
                    "Slack history read failed for one conversation: %s",
                    type(exc).__name__,
                )
            checked[channel] = now
            if done:
                seen[channel] = newest
    except _RateLimited:
        _LOG.info(
            "Slack poll stopped at a rate limit; the rest waits for the next poll"
        )
    return events


def poll(cursor: str | None) -> tuple[list[Event], str]:
    """Every connected workspace; the cursor is {team: {"seen": {channel: last
    ts}, "checked": {channel: poll stamp}}}. A failing workspace keeps its cursor
    and does not stop the others."""
    state = json.loads(cursor) if cursor else {}
    now = f"{time.time():.6f}"
    events, failure, polled = [], None, 0
    for account, ws in _workspaces():
        saved = state.get(ws.team) or {}
        team = {
            "seen": dict(saved.get("seen") or {}),
            "checked": dict(saved.get("checked") or {}),
        }
        try:
            token = accounts.token(_CLIENT, SOURCE, account=account).access_token
            conversations = _list_conversations(token, ws)
            events += _read_history(token, ws, conversations, team, now)
        except accounts.NotConnected:
            continue
        except PermissionError:
            accounts.forget(_CLIENT, SOURCE, account)
            failure = RuntimeError("Slack token rejected")
        except _RateLimited:
            failure = RuntimeError("Slack rate limited")
        except (
            accounts.AccountsError,
            OSError,
            HTTPException,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
        ):
            failure = RuntimeError("Slack poll failed")
        else:
            polled += 1
            state[ws.team] = team
            continue
        _LOG.warning("Slack poll failed for one workspace")
    if failure is not None and not polled:
        raise failure
    return events, json.dumps(state, separators=(",", ":"), sort_keys=True)
