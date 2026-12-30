"""Slack: one internal app per workspace, made and kept by API (NM-305 S12, design 6.8).

Order (the signing secret is live before Slack checks the request URL):
1. `tooling.tokens.rotate` with the pasted configuration refresh token gives a 12 h
   configuration token and a new refresh token; both are sealed at once.
2. `apps.manifest.validate`, then `apps.manifest.create` without event
   subscriptions; the app id, client id, and the sealed client and signing secrets
   are stored (`app_ready`).
3. In the background: a signed `url_verification` probe to the local activity
   listener until it answers (it has read the new signing secret from the broker),
   then `apps.manifest.update` with the request URL and the user events.
4. The operator presses connect on `/accounts`: OAuth v2 with `user_scope` gives a
   user token (token rotation on: 12 h access, refreshed here on demand).

Disconnect revokes the user token (`auth.revoke`) and deletes the app
(`apps.manifest.delete`). A scheduled reconcile exports each app's manifest and
updates it on drift. Secrets live only in `accounts.db` (sealed) and in memory
here; Slack's answers are never logged, and errors carry Slack's error code only.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from urllib.parse import urlencode, urlsplit

from nm_core.sealed import SealedOpenError
from nm_core.webhooks import ACTIVITY_LISTENER

from . import slack_manifest, store
from .errors import ImportRefused

PROVIDER = "slack"
CONFIG_REFRESH = "config_refresh"
CONFIG_ACCESS = "config_access"
CLIENT_SECRET = "client_secret"
SIGNING_SECRET = "signing_secret"
SIGNING_PREVIOUS = "signing_secret_previous"
ACCESS, REFRESH = "access", "refresh"
# A pasted configuration refresh token (Slack: "Refresh Token", xoxe-...).
SHAPE = re.compile(r"xoxe-[A-Za-z0-9-]{20,500}")
AUTHORIZE_URL = "https://slack.com/oauth/v2/authorize"
COOKIE = "nm_oauth_slack"
STATE_TTL = timedelta(minutes=10)
REFRESH_BEFORE = timedelta(minutes=5)
CONFIG_BEFORE = timedelta(minutes=10)
PREVIOUS_KEEP = timedelta(hours=24)
DISCONNECT_WAIT = 15.0  # seconds a disconnect waits for a running reconcile
# Safe to show and store: the error when the configuration token is gone, and
# what a disconnect leaves for the operator when Slack did not delete the app.
CONFIG_MISSING = "config_token_missing: run bin/nm accounts-import slack-config"
APP_LEFT = "the Slack app may still exist: delete it at api.slack.com/apps"
PROBE_TRIES = 15
PROBE_SECONDS = 2.0
UPDATE_TRIES = 4
UPDATE_SECONDS = 10.0
_RESPONSE_BYTES = 1024 * 1024
_CODE = re.compile(r"[a-z0-9_.]{1,64}")
_ID = re.compile(r"[A-Z0-9]{2,32}")
_SCOPE_POINTER = re.compile(r"/oauth_config/scopes/user/([0-9]{1,3})")
_LOG = logging.getLogger("nm_core.accounts.slack")


class SlackError(Exception):
    """A Slack call that failed; `code` is Slack's error code (safe to show)."""

    def __init__(self, code: str, pointers: tuple[str, ...] = ()) -> None:
        super().__init__(code)
        self.code = code
        self.pointers = pointers


class OAuthFailed(Exception):
    """A callback that does not connect; `code` is safe to put in a URL."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class TokenUnavailable(Exception):
    """The user token cannot be refreshed now (the broker answers unavailable)."""


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _needs_admin(code: str) -> bool:
    return any(word in code for word in ("approval", "restricted", "admin"))


# --- the Slack Web API -------------------------------------------------------


def call(method: str, params: dict, *, token: str | None = None) -> dict:
    """One Slack Web API call (form POST); the payload when `ok`, else SlackError."""
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    conn = HTTPSConnection("slack.com", timeout=15)
    try:
        conn.request("POST", f"/api/{method}", urlencode(params), headers)
        with conn.getresponse() as response:
            status, body = response.status, response.read(_RESPONSE_BYTES + 1)
    except OSError, HTTPException:
        raise SlackError("unreachable") from None
    finally:
        conn.close()
    if status == 429:
        raise SlackError("ratelimited")
    try:
        if status != 200 or len(body) > _RESPONSE_BYTES:
            raise ValueError
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise TypeError
    except ValueError, TypeError, RecursionError:
        raise SlackError("bad_response") from None
    if payload.get("ok") is True:
        return payload
    code = payload.get("error")
    pointers = tuple(
        item["pointer"]
        for item in payload.get("errors") or ()
        if isinstance(item, dict) and isinstance(item.get("pointer"), str)
    )
    raise SlackError(
        code if isinstance(code, str) and _CODE.fullmatch(code) else "error",
        pointers[:100],
    )


def _text(value, pattern: re.Pattern | None = None) -> str:
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise SlackError("bad_response")
    if pattern is not None and not pattern.fullmatch(value):
        raise SlackError("bad_response")
    return value


# --- connections ---------------------------------------------------------------


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock(name: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(name, threading.Lock())


def _connection(connection_id: str) -> store.Connection:
    found = store.get_connection(connection_id)
    if found is None or found.provider != PROVIDER:
        raise store.NotConnected
    return found


def _fail(connection_id: str, code: str, *, events: bool = False) -> None:
    """Record a failure: the events state when the app exists, else the status."""
    found = store.get_connection(connection_id)
    if found is None:
        return
    if events or found.status == "connected":
        store.update_connection(
            None, connection_id, identity={"events": "failing", "error": code}
        )
    else:
        status = "needs_admin" if _needs_admin(code) else "failing"
        store.update_connection(
            None, connection_id, status=status, identity={"error": code}
        )
    _LOG.warning("accounts slack: %s", code)


def _config_token(key: bytes, connection_id: str) -> str:
    """A configuration token with 10 min left: the stored one, or a rotation whose
    new refresh token is sealed before the token is used."""
    with _lock(f"config:{connection_id}"):
        found = _connection(connection_id)
        held = store.read_secrets(key, connection_id)
        expires = found.identity.get("config_expires_at")
        if (
            CONFIG_ACCESS in held
            and expires
            and datetime.fromisoformat(expires) - CONFIG_BEFORE > datetime.now(UTC)
        ):
            return held[CONFIG_ACCESS][0]
        if CONFIG_REFRESH not in held:
            raise SlackError(CONFIG_MISSING)
        got = call("tooling.tokens.rotate", {"refresh_token": held[CONFIG_REFRESH][0]})
        token, refresh = _text(got.get("token")), _text(got.get("refresh_token"))
        store.update_connection(
            key,
            connection_id,
            identity={"config_expires_at": _expiry(got.get("exp"))},
            secrets_by_kind={CONFIG_REFRESH: refresh, CONFIG_ACCESS: token},
        )
        return token


def _expiry(exp) -> str:
    """An epoch-seconds expiry (Slack's `exp`), or 12 h from now when absent."""
    if type(exp) is int and exp > 0:
        return _stamp(datetime.fromtimestamp(exp, UTC))
    return _stamp(datetime.now(UTC) + timedelta(hours=12))


def check_shape(value: str) -> None:
    if not SHAPE.fullmatch(value):
        raise ImportRefused("invalid_shape")


def import_config(key: bytes, value: str) -> dict:
    """`bin/nm accounts-import slack-config`: rotate the pasted refresh token, keep
    the workspace's row (one per workspace; a new token for a known workspace keeps
    its app), and make the app when it has none. Events follow in the background."""
    check_shape(value)
    try:
        got = call("tooling.tokens.rotate", {"refresh_token": value})
        team = _text(got.get("team_id"), _ID)
        user = _text(got.get("user_id"), _ID)
        token, refresh = _text(got.get("token")), _text(got.get("refresh_token"))
    except SlackError as failed:
        raise ImportRefused(
            "rejected" if failed.code.startswith("invalid") else "verify_failed"
        ) from None
    config = {CONFIG_REFRESH: refresh, CONFIG_ACCESS: token}
    expires = _expiry(got.get("exp"))
    existing = next(
        (row for row in store.connections_of(PROVIDER) if row.account_id == team),
        None,
    )
    if existing is None:
        saved = store.save_connection(
            key,
            provider=PROVIDER,
            account=team,
            account_id=team,
            identity={
                "team": team,
                "user_id": user,
                "events": "pending",
                "config_expires_at": expires,
            },
            scopes=[],
            secrets_by_kind=config,
            status="app_pending",
        )
    else:
        saved = store.update_connection(
            key,
            existing.id,
            identity={"config_expires_at": expires, "error": None},
            secrets_by_kind=config,
        )
    connection_id = saved["id"]
    if not saved["identity"].get("app_id"):
        try:
            _create(key, connection_id)
        except SlackError as failed:
            _fail(connection_id, failed.code)
    if _connection(connection_id).identity.get("app_id"):
        start_reconcile(
            key, connection_id
        )  # adds the events; else the next reconcile retries
    found = _connection(connection_id)
    return {
        "connection": connection_id,
        "account": found.account,
        "scopes": found.scopes,
        "status": found.status,
    }


def _validated(token: str, dropped) -> list[str]:
    """`dropped` plus the user scopes `apps.manifest.validate` refuses: a
    `DROPPABLE` scope Slack does not accept is dropped once (one more round), and
    the caller records it; any other refused scope raises."""
    dropped = sorted(dropped)
    retried = False
    while True:
        wanted = slack_manifest.manifest(events=False, dropped=dropped)
        try:
            call(
                "apps.manifest.validate", {"manifest": json.dumps(wanted)}, token=token
            )
            return dropped
        except SlackError as failed:
            user = wanted["oauth_config"]["scopes"]["user"]
            refused = [
                user[int(match[1])]
                for pointer in failed.pointers
                if (match := _SCOPE_POINTER.fullmatch(pointer))
                and int(match[1]) < len(user)
            ]
            if (
                retried
                or not refused
                or len(refused) != len(failed.pointers)
                or not set(refused) <= slack_manifest.DROPPABLE
            ):
                raise
            _LOG.warning(
                "accounts slack: scopes refused by Slack: %s", ", ".join(refused)
            )
            retried = True
            dropped = sorted({*dropped, *refused})


def _create(key: bytes, connection_id: str) -> None:
    """Validate, then create the app without events, and seal its credentials."""
    token = _config_token(key, connection_id)
    dropped = _validated(token, ())
    wanted = slack_manifest.manifest(events=False, dropped=dropped)
    created = call(
        "apps.manifest.create", {"manifest": json.dumps(wanted)}, token=token
    )
    credentials = created.get("credentials")
    if not isinstance(credentials, dict):
        raise SlackError("bad_response")
    app_id = _text(created.get("app_id"), _ID)
    client_id = _text(credentials.get("client_id"), re.compile(r"[0-9.]{3,64}"))
    sealed = {
        CLIENT_SECRET: _text(credentials.get("client_secret")),
        SIGNING_SECRET: _text(credentials.get("signing_secret")),
    }
    held = store.read_secrets(key, connection_id)
    if SIGNING_SECRET in held:  # a replaced app: its deliveries verify for 24 h
        sealed[SIGNING_PREVIOUS] = held[SIGNING_SECRET][0]
    store.update_connection(
        key,
        connection_id,
        status="app_ready",
        identity={
            "app_id": app_id,
            "client_id": client_id,
            "dropped_scopes": dropped,
            "events": "pending",
            "error": None,
        },
        secrets_by_kind=sealed,
        drop_kinds=(ACCESS, REFRESH),
        expires_at=None,
    )
    _LOG.info("accounts slack app created")


def probe(signing_secret: str) -> bool:
    """A signed url_verification to the local activity listener: true when it
    answers with the challenge, so Slack's own check will pass."""
    challenge = secrets.token_urlsafe(24)
    body = json.dumps({"type": "url_verification", "challenge": challenge}).encode()
    stamp = str(int(time.time()))
    digest = hmac.new(
        signing_secret.encode(), b"v0:" + stamp.encode() + b":" + body, hashlib.sha256
    ).hexdigest()
    conn = HTTPConnection("127.0.0.1", ACTIVITY_LISTENER.port(os.environ), timeout=3)
    try:
        conn.request(
            "POST",
            slack_manifest.WEBHOOK_PATH,
            body,
            {
                "Content-Type": "application/json",
                "X-Slack-Request-Timestamp": stamp,
                "X-Slack-Signature": f"v0={digest}",
            },
        )
        with conn.getresponse() as response:
            return response.status == 200 and response.read(512) == challenge.encode()
    except OSError, HTTPException, ValueError:
        return False
    finally:
        conn.close()


def _enable_events(key: bytes, connection_id: str, token: str) -> None:
    """Wait until the listener answers for this app, then update its manifest with
    the request URL (the scopes validated first, so a newly added scope Slack
    refuses is dropped and recorded instead of failing every update)."""
    dropped = _validated(
        token, _connection(connection_id).identity.get("dropped_scopes") or ()
    )
    signing = store.read_secrets(key, connection_id)[SIGNING_SECRET][0]
    for attempt in range(PROBE_TRIES):
        if probe(signing):
            break
        if attempt + 1 < PROBE_TRIES:
            time.sleep(PROBE_SECONDS)
    app_id = _connection(connection_id).identity["app_id"]
    wanted = json.dumps(slack_manifest.manifest(events=True, dropped=dropped))
    for attempt in range(UPDATE_TRIES):
        try:
            call(
                "apps.manifest.update",
                {"app_id": app_id, "manifest": wanted},
                token=token,
            )
            break
        except SlackError as failed:
            # Slack checks the URL at once: a listener that has not reloaded the
            # signing secret yet fails it, and the next try passes.
            if attempt + 1 == UPDATE_TRIES or failed.code == "ratelimited":
                raise
            time.sleep(UPDATE_SECONDS)
    store.update_connection(
        None,
        connection_id,
        identity={"events": "on", "error": None, "dropped_scopes": dropped},
    )


def reconcile(key: bytes, connection_id: str) -> None:
    """Make the app when missing (or gone on Slack's side), then match its manifest:
    `apps.manifest.update` on drift. One reconcile per workspace at a time."""
    lock = _lock(f"reconcile:{connection_id}")
    if not lock.acquire(blocking=False):
        return
    try:
        _reconcile(key, connection_id)
    except store.NotConnected:
        pass  # disconnected meanwhile
    except SlackError as failed:
        _fail(connection_id, failed.code, events=failed.code != CONFIG_MISSING)
    except SealedOpenError:
        _LOG.warning("accounts slack: a sealed secret cannot be opened")
    finally:
        lock.release()


def _reconcile(key: bytes, connection_id: str) -> None:
    found = _connection(connection_id)
    if not found.identity.get("app_id"):
        _create(key, connection_id)
        found = _connection(connection_id)
    token = _config_token(key, connection_id)
    dropped = found.identity.get("dropped_scopes") or []
    try:
        exported = call(
            "apps.manifest.export",
            {"app_id": found.identity["app_id"]},
            token=token,
        ).get("manifest")
    except SlackError as failed:
        if failed.code not in ("app_not_found", "invalid_app_id", "invalid_app"):
            raise
        # The app was deleted on Slack's side: make a new one (the old signing
        # secret stays valid 24 h) and ask for consent again.
        store.update_connection(None, connection_id, identity={"app_id": None})
        _create(key, connection_id)
        _enable_events(key, connection_id, token)
        return
    wanted = slack_manifest.manifest(events=True, dropped=dropped)
    if not isinstance(exported, dict) or slack_manifest.drifted(exported, wanted):
        _enable_events(key, connection_id, token)
    elif found.identity.get("events") != "on":
        store.update_connection(
            None, connection_id, identity={"events": "on", "error": None}
        )


def start_reconcile(key: bytes, connection_id: str) -> None:
    thread = threading.Thread(
        target=reconcile,
        args=(key, connection_id),
        name="accounts-slack-reconcile",
        daemon=True,
    )
    thread.start()


def reconcile_all() -> None:
    """Scheduled: reconcile every Slack workspace."""
    from .app import vault  # the running service's key

    if vault.key is None:
        return
    for found in store.connections_of(PROVIDER):
        reconcile(vault.key, found.id)


# --- OAuth v2: the user token ----------------------------------------------------


def start(key: bytes, connection_id: str) -> tuple[str, str]:
    """The authorize URL for one workspace and the cookie value that binds its
    one-use state (10 min)."""
    found = _connection(connection_id)
    client_id = found.identity.get("client_id")
    if not client_id or found.status == "app_pending":
        raise OAuthFailed("no_app")
    redirect = slack_manifest.redirect_url()
    state, cookie = store.put_oauth_state(key, PROVIDER, connection_id, STATE_TTL)
    query = urlencode(
        {
            "client_id": client_id,
            "user_scope": ",".join(
                slack_manifest.scopes(found.identity.get("dropped_scopes") or ())
            ),
            "redirect_uri": redirect,
            "state": state,
            "team": found.account_id,
        }
    )
    return f"{AUTHORIZE_URL}?{query}", cookie


def _take_state(key: bytes, state: str | None, cookie: str | None) -> str:
    """The state's connection id; the state is used up by this call, matched or not."""
    try:
        return store.take_oauth_state(key, PROVIDER, state, cookie)
    except store.OAuthStateRefused as refused:
        raise OAuthFailed(refused.code) from None


def with_missing_scopes(connections: list[dict]) -> list[dict]:
    """Add `missing_scopes` to each connected workspace whose user token lacks a
    scope the app asks for now (a token granted before the scope was added): the
    token keeps working, and `/accounts` offers the reconnect that grants it."""
    for connection in connections:
        if connection["provider"] != PROVIDER or connection["status"] != "connected":
            continue
        granted = set(connection["scopes"])
        wanted = slack_manifest.scopes(
            connection["identity"].get("dropped_scopes") or ()
        )
        if missing := [scope for scope in wanted if scope not in granted]:
            connection["missing_scopes"] = missing
    return connections


def _user_grant(payload: dict) -> tuple[str, str | None, str | None, list[str]]:
    """(access, refresh, expires_at, scopes) of a user token answer: `authed_user`
    on install, top level on a refresh."""
    grant = payload.get("authed_user")
    if not isinstance(grant, dict) or "access_token" not in grant:
        grant = payload
    access = _text(grant.get("access_token"))
    refresh = grant.get("refresh_token")
    expires_in = grant.get("expires_in")
    scope = grant.get("scope")
    return (
        access,
        _text(refresh) if refresh is not None else None,
        _stamp(datetime.now(UTC) + timedelta(seconds=expires_in))
        if type(expires_in) is int and expires_in > 0
        else None,
        sorted(set(scope.split(","))) if isinstance(scope, str) and scope else [],
    )


def finish(
    key: bytes,
    state: str | None,
    cookie: str | None,
    code: str | None,
    error: str | None,
) -> dict:
    """The callback: check the state once, exchange the code, seal the user token."""
    connection_id = _take_state(key, state, cookie)
    found = _connection(connection_id)
    if error is not None or not code or len(code) > 512:
        reason = (
            error if isinstance(error, str) and _CODE.fullmatch(error) else "denied"
        )
        if _needs_admin(reason):
            store.update_connection(
                None, connection_id, status="needs_admin", identity={"error": reason}
            )
        raise OAuthFailed(reason)
    held = store.read_secrets(key, connection_id)
    try:
        payload = call(
            "oauth.v2.access",
            {
                "client_id": found.identity["client_id"],
                "client_secret": held[CLIENT_SECRET][0],
                "code": code,
                "redirect_uri": slack_manifest.redirect_url(),
            },
        )
        access, refresh, expires_at, scopes = _user_grant(payload)
        team = payload.get("team")
        if not isinstance(team, dict) or team.get("id") != found.account_id:
            try:
                call("auth.revoke", {}, token=access)
            except SlackError:
                pass  # the token belongs to another workspace; it is not kept
            raise OAuthFailed("wrong_workspace")
        test = call("auth.test", {}, token=access)
        user_id = _text(test.get("user_id"), _ID)
        domain = urlsplit(_text(test.get("url"))).hostname or ""
        domain = domain.removesuffix(".slack.com") or found.account_id
    except SlackError as failed:
        if _needs_admin(failed.code):
            store.update_connection(
                None,
                connection_id,
                status="needs_admin",
                identity={"error": failed.code},
            )
        raise OAuthFailed(failed.code) from None
    tokens = {ACCESS: access}
    if refresh is not None:
        tokens[REFRESH] = refresh
    saved = store.update_connection(
        key,
        connection_id,
        account=domain,
        status="connected",
        scopes=scopes,
        expires_at=expires_at,
        identity={
            "team_name": team.get("name")
            if isinstance(team.get("name"), str)
            else None,
            "domain": domain,
            "user": test.get("user") if isinstance(test.get("user"), str) else None,
            "user_id": user_id,
            "error": None,
        },
        secrets_by_kind=tokens,
        drop_kinds=() if refresh is not None else (REFRESH,),
    )
    if saved is None:
        raise OAuthFailed("disconnected")
    _LOG.info("accounts slack workspace connected")
    return saved


def access_token(key: bytes, connection: store.Connection) -> tuple[str, str | None]:
    """The user token and its expiry, refreshed (one refresh at a time per
    workspace) when within 5 min of expiry."""
    with _lock(f"token:{connection.id}"):
        found = _connection(connection.id)
        held = store.read_secrets(key, connection.id)
        if ACCESS not in held:
            raise store.NotConnected
        expires = found.expires_at
        if expires is None or (
            datetime.fromisoformat(expires) - REFRESH_BEFORE > datetime.now(UTC)
        ):
            return held[ACCESS][0], expires
        if REFRESH not in held:
            raise TokenUnavailable
        try:
            payload = call(
                "oauth.v2.access",
                {
                    "grant_type": "refresh_token",
                    "refresh_token": held[REFRESH][0],
                    "client_id": found.identity["client_id"],
                    "client_secret": held[CLIENT_SECRET][0],
                },
            )
            access, refresh, expires_at, _ = _user_grant(payload)
        except SlackError as failed:
            if failed.code.startswith("invalid") or failed.code in (
                "token_revoked",
                "token_expired",
            ):
                store.update_connection(
                    None,
                    connection.id,
                    status="failing",
                    identity={"error": failed.code},
                )
            _LOG.warning("accounts slack token refresh failed: %s", failed.code)
            raise TokenUnavailable from None
        tokens = {ACCESS: access}
        if refresh is not None:
            tokens[REFRESH] = refresh
        store.update_connection(
            key, connection.id, expires_at=expires_at, secrets_by_kind=tokens
        )
        return access, expires_at


def disconnect(key: bytes | None, connection_id: str) -> str | None:
    """Revoke the user token, delete the app, then the connection, all under the
    workspace's reconcile lock so no reconcile makes the app again meanwhile. Slack
    calls are best effort; the connection goes anyway. The answer is what the
    operator must still do (an app left on Slack), or None."""
    lock = _lock(f"reconcile:{connection_id}")
    locked = lock.acquire(timeout=DISCONNECT_WAIT)
    try:
        left = _disconnect(key, connection_id) or not locked
        store.delete_connection(connection_id)
    finally:
        if locked:
            lock.release()
    return APP_LEFT if left else None


def _disconnect(key: bytes | None, connection_id: str) -> bool:
    """The Slack side of a disconnect; True when the app may be left on Slack."""
    found = store.get_connection(connection_id)
    if found is None:
        return False
    app_id = found.identity.get("app_id")
    if key is None:
        return bool(app_id)
    try:
        held = store.read_secrets(key, connection_id)
    except SealedOpenError:
        return bool(app_id)
    if ACCESS in held:
        try:
            call("auth.revoke", {}, token=held[ACCESS][0])
        except SlackError as failed:
            _LOG.warning("accounts slack revoke failed: %s", failed.code)
    if not app_id:
        return False
    try:
        token = _config_token(key, connection_id)
        call("apps.manifest.delete", {"app_id": app_id}, token=token)
    except (SlackError, store.NotConnected, SealedOpenError) as failed:
        _LOG.warning(
            "accounts slack app delete failed: %s",
            getattr(failed, "code", type(failed).__name__),
        )
        return True
    return False


def webhook_secrets(key: bytes) -> list[dict]:
    """One row per workspace app: its team, app id, current signing secret, and the
    previous one for 24 h after the app was replaced. Activity only."""
    cutoff = _stamp(datetime.now(UTC) - PREVIOUS_KEEP)
    rows = []
    for found in store.connections_of(PROVIDER):
        app_id = found.identity.get("app_id")
        if not app_id:
            continue
        held = store.read_secrets(key, found.id)
        if SIGNING_SECRET not in held:
            continue
        row = {
            "connection": found.id,
            "account": found.account_id,
            "app_id": app_id,
            "current": held[SIGNING_SECRET][0],
        }
        previous = held.get(SIGNING_PREVIOUS)
        if previous is not None and previous[1] >= cutoff:
            row["previous"] = previous[0]
        rows.append(row)
    return rows
