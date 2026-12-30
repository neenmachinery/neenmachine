"""Client of the accounts token broker (NM-305): HTTP/1.1 over a unix socket.

The broker listens only on `$NM_DATA_DIR/accounts/broker.sock` (directory 0700),
never on a TCP port, so no tailnet client can reach it. A caller names itself
(`client`); the broker's reviewed policy decides what it gets and audits every
grant and refusal.

`token` caches a grant until 5 minutes before `expires_at`, or until `forget` when
`expires_at` is null (the caller forgets after a provider 401). No method logs,
prints, or puts a token in an exception.
"""

from __future__ import annotations

import json
import os
import socket
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection, HTTPException
from pathlib import Path

from .config import data_dir
from .errors import SafeError

SOCKET_NAME = "broker.sock"
CLIENT_HEADER = "X-NM-Client"
TIMEOUT = 15.0
# An import waits for the broker's own provider check (15 s), so it waits longer.
IMPORT_TIMEOUT = 45.0
RESPONSE_BYTES = 1024 * 1024
REFRESH_BEFORE = timedelta(minutes=5)


def socket_path(*, environ: Mapping[str, str] = os.environ) -> Path:
    return data_dir(environ=environ) / "accounts" / SOCKET_NAME


class AccountsError(SafeError):
    """A broker answer other than success; `code` is the broker's error code."""

    def __init__(self, code: str) -> None:
        super().__init__(f"accounts: {code}")
        self.code = code


class Unavailable(AccountsError):
    """The broker is not running, or its key is unavailable (Keychain locked)."""


class NotConnected(AccountsError):
    """No connected account for the provider (or the named account)."""


class Ambiguous(AccountsError):
    """Several accounts are connected for the provider and none was named."""


class Refused(AccountsError):
    """The broker refused the request (policy, shape, or verification)."""


_ERRORS: dict[int, type[AccountsError]] = {
    404: NotConnected,
    409: Ambiguous,
    503: Unavailable,
}


@dataclass(frozen=True, slots=True)
class Token:
    access_token: str = field(repr=False)
    expires_at: str | None
    scopes: tuple[str, ...]
    account: str

    def fresh(self, now: datetime) -> bool:
        if self.expires_at is None:
            return True
        try:
            expires = datetime.fromisoformat(self.expires_at)
        except ValueError:
            return False
        return now < expires - REFRESH_BEFORE


class _UnixConnection(HTTPConnection):
    def __init__(self, path: Path, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect(str(self._path))
        except BaseException:
            sock.close()
            raise
        self.sock = sock


def request(
    method: str,
    path: str,
    client: str,
    body: dict | None = None,
    *,
    at: Path | None = None,
    timeout: float = TIMEOUT,
) -> dict:
    """One broker call; return the JSON object or raise an `AccountsError`."""
    conn = _UnixConnection(at or socket_path(), timeout)
    headers = {CLIENT_HEADER: client}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, data, headers)
        with conn.getresponse() as response:
            status = response.status
            raw = response.read(RESPONSE_BYTES + 1)
    except OSError, HTTPException:
        raise Unavailable("unavailable") from None
    finally:
        conn.close()
    try:
        payload = json.loads(raw) if len(raw) <= RESPONSE_BYTES else None
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise Unavailable("unavailable")
    if status == 200:
        return payload
    code = payload.get("error")
    code = (
        code
        if isinstance(code, str) and code.isascii() and len(code) < 64
        else "refused"
    )
    raise _ERRORS.get(status, Refused)(code)


_cache: dict[tuple[str, str, str, str | None], Token] = {}
_lock = threading.Lock()


def token(
    client: str,
    provider: str,
    purpose: str = "read",
    *,
    account: str | None = None,
    at: Path | None = None,
) -> Token:
    """The provider token for `client`, from the cache or the broker (the socket
    under `at` when the caller is not a service with `NM_DATA_DIR`)."""
    key = (client, provider, purpose, account)
    now = datetime.now(UTC)
    with _lock:
        cached = _cache.get(key)
    if cached is not None and cached.fresh(now):
        return cached
    body: dict = {"client": client, "provider": provider, "purpose": purpose}
    if account is not None:
        body["account"] = account
    payload = request("POST", "/v1/token", client, body, at=at)
    try:
        scopes = payload["scopes"]
        if not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
            raise TypeError
        grant = Token(
            access_token=_text(payload["access_token"]),
            expires_at=None
            if payload["expires_at"] is None
            else _text(payload["expires_at"]),
            scopes=tuple(scopes),
            account=_text(payload["account"]),
        )
    except KeyError, TypeError:
        raise Unavailable("unavailable") from None
    with _lock:
        _cache[key] = grant
    return grant


def _text(value) -> str:
    if not isinstance(value, str) or not value:
        raise TypeError
    return value


def forget(client: str, provider: str, account: str | None = None) -> None:
    """Drop cached tokens of a provider (of one account when named), for example
    after the provider said 401."""
    with _lock:
        for key in [
            key
            for key in _cache
            if key[:2] == (client, provider) and account in (None, key[3])
        ]:
            del _cache[key]


def cached_tokens() -> tuple[str, ...]:
    """Tokens this process holds now, so text from a provider can be redacted."""
    with _lock:
        return tuple(grant.access_token for grant in _cache.values())


def connections(client: str, *, at: Path | None = None) -> dict:
    """Metadata only: `{key, connections: [...]}`."""
    return request("GET", "/v1/connections", client, at=at)


def webhook_secrets(client: str, provider: str) -> list[bytes]:
    """The provider's webhook secrets (each connection's current and previous), for
    the client's signature checks; never logged or returned anywhere."""
    payload = request("GET", f"/v1/webhook-secrets/{provider}", client)
    rows = payload.get("secrets")
    if not isinstance(rows, list):
        raise Unavailable("unavailable")
    found = []
    for row in rows:
        if not isinstance(row, dict):
            raise Unavailable("unavailable")
        for name in ("current", "previous"):
            value = row.get(name)
            if isinstance(value, str) and value:
                found.append(value.encode())
    return found


def reconcile(client: str, provider: str) -> None:
    """Ask accounts to reconcile the provider's hooks soon (it runs in the background)."""
    request("POST", f"/v1/reconcile/{provider}", client, {})


def import_secret(provider: str, kind: str, value: str) -> dict:
    """Send a secret to the broker (deploy CLI only); the answer never holds it."""
    return request(
        "POST",
        "/v1/import",
        "accounts-cli",
        {"provider": provider, "kind": kind, "value": value},
        timeout=IMPORT_TIMEOUT,
    )
