"""Google (NM-305 S13): the OAuth web client, one connection per Google account,
and the Calendar push channels accounts creates for each.

- The client id and secret enter only through `bin/nm accounts-import google-client`
  (the broker's import); the secret is sealed, the id is not a secret.
- `start` makes an authorize URL: 32 random bytes of state and a PKCE S256 verifier,
  stored as a hash and a sealed value for 10 minutes and bound to an HttpOnly cookie.
  `finish` takes the state once, checks the cookie, exchanges the code with the
  verifier and the client secret, and seals the access and refresh tokens. No token
  is put in a URL, a response body, or a log.
- `access_token` refreshes 5 minutes before expiry (the broker calls it).
- `finish` compares the granted scopes with `GRANTS`: a consent that left one out
  (Google's granular consent) is saved as `missing_scopes`, and `/accounts` offers
  a reconnect.
- `reconcile` keeps one `calendarList.watch` channel and one `events.watch` channel
  per calendar, each with a new UUID and a random 32-byte token (the webhook's
  signature, sealed). A channel past 75% of its lifetime (read from Google's
  `expiration`) is replaced: the new channel first; the old one is stopped at the
  first reconcile after the new one is `HANDOVER` old, so activity (which reloads
  the channel tokens every 60 s) has the new token before the old channel ends.
  A calendar whose watch Google refuses (holiday, birthday, and contacts calendars
  answer `pushNotSupportedForRequestedResource`) is `poll_only`: activity reads it
  every 60 s. The push state is `failed` only when the address itself is refused
  (the calendar list's watch, or every calendar's): activity then reads them all
  every 60 s.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import quote, urlencode

from nm_core.db import connect, transaction
from nm_core.google_api import (
    AUTHORIZE_URL,
    CALENDAR,
    REVOKE_URL,
    TOKEN_URL,
    GoogleUnavailable,
    calendar_ids,
    call,
    error_reason,
)
from nm_core.pages import pages_origins
from nm_core.sealed import Sealed, SealedOpenError, open_sealed, seal
from nm_core.webhooks import WEBHOOK_HTTPS

from . import store
from .errors import ImportRefused

_LOG = logging.getLogger("nm_core.accounts.google")
PROVIDER = "google"
# The data scopes the connection needs; the identity scopes come back under other
# names (`email` as `.../auth/userinfo.email`) and are proved by the ID token.
GRANTS = (
    "https://mail.google.com/",
    "https://www.googleapis.com/auth/gmail.settings.basic",
    "https://www.googleapis.com/auth/calendar",
)
SCOPES = (*GRANTS, "openid", "email")
MISSING_SCOPES = "missing_scopes"
CALLBACK_PATH = "/accounts/api/oauth/google/callback"
WEBHOOK_PATH = "/webhooks/google"
COOKIE = "nm_oauth_google"
STATE_TTL = timedelta(minutes=10)
REFRESH_BEFORE = timedelta(minutes=5)
RENEW_FRACTION = 0.75
HANDOVER = timedelta(minutes=3)  # activity reloads channel tokens every 60 s
ACCESS, REFRESH = "access", "refresh"
LIST = ""  # the calendar id of the calendarList channel
_CLIENT_ID = re.compile(r"[0-9]{1,30}-[a-z0-9]{1,64}\.apps\.googleusercontent\.com")
_CLIENT_SECRET = re.compile(r"[A-Za-z0-9_-]{16,128}")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS google_client (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    client_id TEXT NOT NULL,
    nonce BLOB NOT NULL,
    ciphertext BLOB NOT NULL,
    key_version INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_states (
    state_hash TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    cookie_hash TEXT NOT NULL,
    nonce BLOB NOT NULL,
    ciphertext BLOB NOT NULL,
    key_version INTEGER NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS google_channels (
    channel_id TEXT PRIMARY KEY,
    connection_id TEXT NOT NULL REFERENCES connections (id) ON DELETE CASCADE,
    calendar_id TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    nonce BLOB NOT NULL,
    ciphertext BLOB NOT NULL,
    key_version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    renew_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS google_push (
    connection_id TEXT PRIMARY KEY REFERENCES connections (id) ON DELETE CASCADE,
    state TEXT NOT NULL,
    error TEXT,
    calendars INTEGER NOT NULL,
    poll_only TEXT NOT NULL DEFAULT '[]',
    renew_at TEXT,
    checked_at TEXT NOT NULL
);
"""


class NoClient(Exception):
    """No Google OAuth client is imported yet."""


class NoOrigin(Exception):
    """NM_PAGES_ORIGIN is unset, so the redirect and push addresses are unknown."""


class OAuthFailed(Exception):
    """A callback that does not connect; `code` is safe to put in a URL."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def initialize() -> None:
    with closing(connect(store.SERVICE)) as db:
        db.executescript(_SCHEMA)


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _context(*parts) -> str:
    return json.dumps([PROVIDER, *parts, store.KEY_VERSION], separators=(",", ":"))


def _open(key: bytes, row, context: str) -> str:
    return open_sealed(key, Sealed(row["nonce"], row["ciphertext"]), context).decode()


# --- addresses -------------------------------------------------------------


def _app_origin() -> str:
    try:
        _, app = pages_origins(os.environ.get("NM_PAGES_ORIGIN", ""))
    except ValueError:
        raise NoOrigin() from None
    return app


def redirect_uri() -> str:
    """The exact URI to register on the OAuth client: the gateway (443) callback."""
    return _app_origin() + CALLBACK_PATH


def push_address() -> str:
    """The Funnel address Calendar channels post to."""
    return f"{_app_origin()}:{WEBHOOK_HTTPS}{WEBHOOK_PATH}"


# --- the OAuth client ------------------------------------------------------


def check_client(value: str) -> tuple[str, str]:
    """`<client id> <client secret>` on one line."""
    parts = value.split()
    if (
        len(parts) != 2
        or not _CLIENT_ID.fullmatch(parts[0])
        or not _CLIENT_SECRET.fullmatch(parts[1])
    ):
        raise ImportRefused("invalid_shape")
    return parts[0], parts[1]


def _verify_client(client_id: str, client_secret: str) -> None:
    """Exchange a code that cannot exist: Google names a bad client
    (`invalid_client`) before it looks at the code (`invalid_grant`)."""
    try:
        redirect = redirect_uri()
    except NoOrigin:
        redirect = "https://localhost" + CALLBACK_PATH
    try:
        status, payload = call(
            "POST",
            TOKEN_URL,
            form={
                "grant_type": "authorization_code",
                "code": "nm-client-check",
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect,
            },
        )
    except GoogleUnavailable:
        raise ImportRefused("verify_failed") from None
    if payload.get("error") in ("invalid_client", "unauthorized_client"):
        raise ImportRefused("rejected")
    if status >= 500:
        raise ImportRefused("verify_failed")


def import_client(key: bytes, value: str) -> dict:
    """Check, verify, and store (replace) the OAuth client; never echo the secret."""
    client_id, client_secret = check_client(value)
    _verify_client(client_id, client_secret)
    sealed = seal(key, client_secret.encode(), _context("client", "client_secret"))
    with closing(connect(store.SERVICE)) as db, transaction(db, write=True):
        db.execute(
            """
            INSERT INTO google_client (id, client_id, nonce, ciphertext, key_version,
                created_at)
            VALUES (1, ?, ?, ?, ?, ?)
            ON CONFLICT (id) DO UPDATE SET client_id = excluded.client_id,
                nonce = excluded.nonce, ciphertext = excluded.ciphertext,
                key_version = excluded.key_version, created_at = excluded.created_at
            """,
            (
                client_id,
                sealed.nonce,
                sealed.ciphertext,
                store.KEY_VERSION,
                store.now(),
            ),
        )
    _LOG.info("accounts google client stored")
    return {
        "connection": None,
        "account": "oauth client",
        "scopes": list(SCOPES),
        "status": "client_ready",
    }


def has_client() -> bool:
    with closing(connect(store.SERVICE)) as db:
        return db.execute("SELECT 1 FROM google_client").fetchone() is not None


def _client(key: bytes) -> tuple[str, str]:
    with closing(connect(store.SERVICE)) as db:
        row = db.execute("SELECT * FROM google_client WHERE id = 1").fetchone()
    if row is None:
        raise NoClient()
    return row["client_id"], _open(key, row, _context("client", "client_secret"))


# --- OAuth -----------------------------------------------------------------


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def start(key: bytes) -> tuple[str, str]:
    """A new authorize URL and the cookie value that binds its state."""
    client_id, _ = _client(key)
    redirect = redirect_uri()
    state = secrets.token_urlsafe(32)
    cookie = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    state_hash = _hash(state)
    sealed = seal(key, verifier.encode(), _context("oauth_state", state_hash))
    now = datetime.now(UTC)
    with closing(connect(store.SERVICE)) as db, transaction(db, write=True):
        db.execute("DELETE FROM oauth_states WHERE expires_at < ?", (_stamp(now),))
        db.execute(
            """
            INSERT INTO oauth_states (state_hash, provider, cookie_hash, nonce,
                ciphertext, key_version, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                state_hash,
                PROVIDER,
                _hash(cookie),
                sealed.nonce,
                sealed.ciphertext,
                store.KEY_VERSION,
                _stamp(now + STATE_TTL),
            ),
        )
    query = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "state": state,
            "code_challenge": _challenge(verifier),
            "code_challenge_method": "S256",
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
        }
    )
    return f"{AUTHORIZE_URL}?{query}", cookie


def _take_state(key: bytes, state: str | None, cookie: str | None) -> str:
    """The state's verifier; the state is used up by this call, matched or not."""
    if not state or not cookie or len(state) > 256 or len(cookie) > 256:
        raise OAuthFailed("state")
    state_hash = _hash(state)
    with closing(connect(store.SERVICE)) as db, transaction(db, write=True):
        row = db.execute(
            "SELECT * FROM oauth_states WHERE state_hash = ? AND provider = ?",
            (state_hash, PROVIDER),
        ).fetchone()
        db.execute("DELETE FROM oauth_states WHERE state_hash = ?", (state_hash,))
    if row is None:
        raise OAuthFailed("state")
    if not hmac.compare_digest(row["cookie_hash"], _hash(cookie)):
        raise OAuthFailed("state")
    if _parse(row["expires_at"]) <= datetime.now(UTC):
        raise OAuthFailed("expired")
    try:
        return _open(key, row, _context("oauth_state", state_hash))
    except SealedOpenError:
        raise OAuthFailed("state") from None


def _claims(id_token) -> dict:
    """The ID token's claims. It came straight from Google's token endpoint over
    TLS, so its signature needs no check (OpenID Connect Core 3.1.3.7)."""
    try:
        payload = id_token.split(".")[1]
        claims = json.loads(
            base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        )
        email, subject = claims["email"], claims["sub"]
        if not (isinstance(email, str) and email and isinstance(subject, str)):
            raise ValueError
    except AttributeError, IndexError, KeyError, ValueError, TypeError:
        raise OAuthFailed("identity") from None
    return {"email": email[:320], "sub": subject[:128]}


def _expiry(payload: dict) -> str:
    seconds = payload.get("expires_in")
    if not isinstance(seconds, int) or seconds <= 0:
        seconds = 3600
    return _stamp(datetime.now(UTC) + timedelta(seconds=seconds))


def finish(key: bytes, state: str | None, cookie: str | None, code: str | None) -> dict:
    """Connect (or reconnect) the Google account that consented; its metadata."""
    verifier = _take_state(key, state, cookie)
    if not code or len(code) > 2048:
        raise OAuthFailed("denied")
    client_id, client_secret = _client(key)
    status, payload = call(
        "POST",
        TOKEN_URL,
        form={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri(),
            "code_verifier": verifier,
        },
    )
    access, refresh = payload.get("access_token"), payload.get("refresh_token")
    if status != 200 or not isinstance(access, str) or not access:
        raise OAuthFailed("exchange")
    if not isinstance(refresh, str) or not refresh:
        raise OAuthFailed("no_refresh_token")
    claims = _claims(payload.get("id_token"))
    scope = payload.get("scope")
    scopes = sorted(scope.split()) if isinstance(scope, str) else []
    saved = store.save_connection(
        key,
        provider=PROVIDER,
        account=claims["email"],
        account_id=claims["sub"],
        identity={"email": claims["email"]},
        scopes=scopes,
        secrets_by_kind={ACCESS: access, REFRESH: refresh},
        expires_at=_expiry(payload),
    )
    if missing_scopes(scopes):
        store.set_status(saved["id"], MISSING_SCOPES)
        saved["status"] = MISSING_SCOPES
        _LOG.warning("accounts google connected without every scope; reconnect")
    else:
        _LOG.info("accounts google connected")
    return saved


def missing_scopes(granted) -> list[str]:
    """The data scopes a consent did not grant."""
    return [scope for scope in GRANTS if scope not in granted]


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock(name: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(name, threading.Lock())


def access_token(key: bytes, connection: store.Connection) -> tuple[str, str | None]:
    """The access token and its expiry, refreshed when it ends within 5 minutes.
    A refresh Google refuses marks the connection `refresh_failed`."""
    with _lock(f"refresh:{connection.id}"):
        current = store.get_connection(connection.id) or connection
        expires = current.expires_at
        if expires and _parse(expires) - datetime.now(UTC) > REFRESH_BEFORE:
            return store.open_secret(key, current, ACCESS), expires
        refresh = store.open_secret(key, current, REFRESH)
        try:
            client_id, client_secret = _client(key)
        except NoClient:
            raise GoogleUnavailable() from None
        status, payload = call(
            "POST",
            TOKEN_URL,
            form={
                "grant_type": "refresh_token",
                "refresh_token": refresh,
                "client_id": client_id,
                "client_secret": client_secret,
            },
        )
        access = payload.get("access_token")
        if status in (400, 401) and payload.get("error") in (
            "invalid_grant",
            "invalid_client",
            "unauthorized_client",
        ):
            store.set_status(current.id, "refresh_failed")
            _LOG.warning("accounts google refresh refused; reconnect in /accounts")
            raise store.NotConnected
        if status != 200 or not isinstance(access, str) or not access:
            raise GoogleUnavailable()
        renewed = {ACCESS: access}
        if isinstance(payload.get("refresh_token"), str) and payload["refresh_token"]:
            renewed[REFRESH] = payload["refresh_token"]
        expires = _expiry(payload)
        store.update_secrets(key, current, renewed, expires)
        return access, expires


# --- Calendar push channels ------------------------------------------------


@dataclass(frozen=True)
class _Channel:
    channel_id: str
    calendar_id: str
    resource_id: str
    created_at: datetime
    expires_at: datetime
    renew_at: datetime


def _channels(connection_id: str) -> list[_Channel]:
    with closing(connect(store.SERVICE)) as db:
        rows = db.execute(
            "SELECT * FROM google_channels WHERE connection_id = ?", (connection_id,)
        ).fetchall()
    return [
        _Channel(
            row["channel_id"],
            row["calendar_id"],
            row["resource_id"],
            _parse(row["created_at"]),
            _parse(row["expires_at"]),
            _parse(row["renew_at"]),
        )
        for row in rows
    ]


def _watch_url(calendar_id: str) -> str:
    if calendar_id == LIST:
        return f"{CALENDAR}/users/me/calendarList/watch"
    return f"{CALENDAR}/calendars/{quote(calendar_id, safe='')}/events/watch"


def _watch(
    key: bytes, connection: store.Connection, token: str, calendar_id: str, address: str
) -> str | None:
    """Create one channel and store it; None, or Google's reason for refusing."""
    channel_id = str(uuid.uuid4())
    channel_token = secrets.token_urlsafe(32)
    try:
        status, payload = call(
            "POST",
            _watch_url(calendar_id),
            token=token,
            json_body={
                "id": channel_id,
                "type": "web_hook",
                "address": address,
                "token": channel_token,
            },
        )
    except GoogleUnavailable:
        return "unreachable"
    if status != 200:
        return error_reason(payload)
    resource_id, expiration = payload.get("resourceId"), payload.get("expiration")
    try:
        expires = datetime.fromtimestamp(int(expiration) / 1000, UTC)
    except TypeError, ValueError, OverflowError:
        return "bad_expiration"
    if not isinstance(resource_id, str) or not resource_id:
        return "bad_resource"
    created = datetime.now(UTC)
    if expires <= created:
        return "bad_expiration"
    renew = created + (expires - created) * RENEW_FRACTION
    sealed = seal(
        key,
        channel_token.encode(),
        _context(connection.id, "channel_token", channel_id),
    )
    with closing(connect(store.SERVICE)) as db, transaction(db, write=True):
        db.execute(
            """
            INSERT INTO google_channels (channel_id, connection_id, calendar_id,
                resource_id, nonce, ciphertext, key_version, created_at, expires_at,
                renew_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                channel_id,
                connection.id,
                calendar_id,
                resource_id[:256],
                sealed.nonce,
                sealed.ciphertext,
                store.KEY_VERSION,
                _stamp(created),
                _stamp(expires),
                _stamp(renew),
            ),
        )
    return None


def _stop(token: str | None, channel: _Channel) -> None:
    """Stop a channel at Google (best effort: it also ends at its expiry), then
    forget it."""
    if token is not None:
        try:
            call(
                "POST",
                f"{CALENDAR}/channels/stop",
                token=token,
                json_body={"id": channel.channel_id, "resourceId": channel.resource_id},
            )
        except GoogleUnavailable:
            pass
    with closing(connect(store.SERVICE)) as db, transaction(db, write=True):
        db.execute(
            "DELETE FROM google_channels WHERE channel_id = ?", (channel.channel_id,)
        )


def _set_push(
    connection_id: str,
    state: str,
    error: str | None,
    calendars: int,
    renew_at: str | None,
    poll_only: list[str] | None = None,
) -> None:
    with closing(connect(store.SERVICE)) as db, transaction(db, write=True):
        db.execute(
            """
            INSERT INTO google_push (connection_id, state, error, calendars,
                poll_only, renew_at, checked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (connection_id) DO UPDATE SET state = excluded.state,
                error = excluded.error, calendars = excluded.calendars,
                poll_only = excluded.poll_only, renew_at = excluded.renew_at,
                checked_at = excluded.checked_at
            """,
            (
                connection_id,
                state,
                error,
                calendars,
                json.dumps(poll_only or []),
                renew_at,
                store.now(),
            ),
        )


def _watch_all(
    key: bytes,
    connection: store.Connection,
    token: str,
    targets: list[str],
    address: str,
    now: datetime,
) -> dict[str, str]:
    """A channel for each target without a current one; Google's reason by target
    for each refusal. A refused calendar list means the address itself is refused,
    so no calendar is tried after it."""
    current = {
        channel.calendar_id
        for channel in _channels(connection.id)
        if channel.renew_at > now
    }
    errors: dict[str, str] = {}
    for target in targets:
        if target in current:
            continue
        error = _watch(key, connection, token, target, address)
        if error is not None:
            errors[target] = error
            if target == LIST:
                break
    return errors


def _retire(token: str, connection_id: str, targets: list[str], now: datetime) -> None:
    """Stop the channels of calendars no longer listed, and each replaced channel
    once its successor is `HANDOVER` old (activity has its token by then)."""
    channels = _channels(connection_id)
    for channel in channels:
        handed_over = channel.renew_at <= now and any(
            other.calendar_id == channel.calendar_id
            and other.renew_at > now
            and other.created_at + HANDOVER <= now
            for other in channels
        )
        if channel.calendar_id not in targets or handed_over:
            _stop(token, channel)


def reconcile(key: bytes, connection_id: str) -> None:
    """Make the account's channels match its calendar list (see module doc)."""
    with _lock(f"reconcile:{connection_id}"):
        connection = store.get_connection(connection_id)
        if connection is None:
            return
        try:
            token, _ = access_token(key, connection)
            calendars = calendar_ids(token)
        except store.NotConnected, GoogleUnavailable, SealedOpenError:
            _set_push(connection_id, "failed", "token", 0, None)
            return
        if calendars is None:
            _set_push(connection_id, "failed", "calendar_list", 0, None)
            return
        now = datetime.now(UTC)
        for channel in _channels(connection_id):
            if channel.expires_at <= now:
                _stop(None, channel)
        targets = [LIST, *calendars]
        try:
            errors = _watch_all(key, connection, token, targets, push_address(), now)
        except NoOrigin:
            errors = {LIST: "no_origin"}
        _retire(token, connection_id, targets, now)
        remaining = _channels(connection_id)
        covered = {channel.calendar_id for channel in remaining}
        poll_only = [calendar for calendar in calendars if calendar not in covered]
        error = errors.get(LIST)
        if error is None and calendars and all(cal in errors for cal in calendars):
            error = errors[calendars[0]]  # every calendar refused: the address
        renew = min(
            (channel.renew_at for channel in remaining if channel.renew_at > now),
            default=None,
        )
        _set_push(
            connection_id,
            "failed" if error else "ok",
            error,
            len(calendars),
            _stamp(renew) if renew else None,
            poll_only,
        )
        if error:
            _LOG.warning("accounts google push failed: %s", error)
        elif poll_only:
            _LOG.info("accounts google push refused for %d calendars", len(poll_only))


def reconcile_all() -> None:
    """Scheduled: reconcile every connected Google account."""
    from .app import vault  # the running service's key

    if vault.key is None:
        return
    for connection in store.connections_of(PROVIDER):
        reconcile(vault.key, connection.id)


def reconcile_account(key: bytes, account: str) -> bool:
    """Reconcile one account by its email (activity saw the calendar list change)."""
    matched = [c for c in store.connections_of(PROVIDER) if c.account == account]
    for connection in matched:
        reconcile(key, connection.id)
    return bool(matched)


def channel_secrets(key: bytes) -> list[dict]:
    """One row per live channel: its id, account, calendar, and token."""
    now = _stamp(datetime.now(UTC))
    with closing(connect(store.SERVICE)) as db:
        rows = db.execute(
            """
            SELECT g.*, c.account FROM google_channels g
            JOIN connections c ON c.id = g.connection_id
            WHERE g.expires_at > ? AND c.status = 'connected'
            ORDER BY g.channel_id
            """,
            (now,),
        ).fetchall()
    result = []
    for row in rows:
        try:
            token = _open(
                key,
                row,
                _context(row["connection_id"], "channel_token", row["channel_id"]),
            )
        except SealedOpenError:
            continue
        result.append(
            {
                "connection": row["connection_id"],
                "account": row["account"],
                "channel": row["channel_id"],
                "calendar": row["calendar_id"],
                "current": token,
                "previous": None,
            }
        )
    return result


def disconnect(key: bytes | None, connection_id: str) -> None:
    """Stop the account's channels and revoke its grant (best effort); the caller
    then deletes the connection."""
    connection = store.get_connection(connection_id)
    if connection is None or key is None:
        return
    token = None
    try:
        token, _ = access_token(key, connection)
    except store.NotConnected, GoogleUnavailable, SealedOpenError:
        pass
    for channel in _channels(connection_id):
        _stop(token, channel)
    try:
        refresh = store.open_secret(key, connection, REFRESH)
        call("POST", REVOKE_URL, form={"token": refresh})
    except store.NotConnected, GoogleUnavailable, SealedOpenError:
        pass
    _LOG.info("accounts google disconnected")


def with_push(connections: list[dict]) -> list[dict]:
    """Add each Google connection's push state (metadata only)."""
    with closing(connect(store.SERVICE)) as db:
        rows = {
            row["connection_id"]: row
            for row in db.execute("SELECT * FROM google_push").fetchall()
        }
    for connection in connections:
        if connection["provider"] != PROVIDER:
            continue
        row = rows.get(connection["id"])
        connection["push"] = (
            {
                "state": row["state"],
                "error": row["error"],
                "calendars": row["calendars"],
                "poll_only": json.loads(row["poll_only"]),
                "renew_at": row["renew_at"],
            }
            if row
            else {
                "state": "pending",
                "error": None,
                "calendars": 0,
                "poll_only": [],
                "renew_at": None,
            }
        )
        if connection["status"] == MISSING_SCOPES:
            connection["missing_scopes"] = missing_scopes(connection["scopes"])
    return connections


def page_state() -> dict:
    """What the page needs to offer `connect google`: never a secret."""
    try:
        redirect: str | None = redirect_uri()
    except NoOrigin:
        redirect = None
    return {"client": has_client(), "redirect_uri": redirect}
