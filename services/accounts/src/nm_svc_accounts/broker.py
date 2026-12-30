"""The token broker: HTTP/1.1 on a unix socket, never a TCP port (design section 8).

Endpoints:
- `POST /v1/token {client, provider, purpose, account?}` -> `{access_token, expires_at,
  scopes, account}`; `409 ambiguous_account` when several connections match.
- `GET /v1/webhook-secrets/{provider}` (activity) -> `{secrets: [...]}`: by default
  each connection's `{connection, current, previous?}` (`previous` only for 24 h after
  a rotation); Slack: one row per workspace app `{connection, account, app_id,
  current, previous?}`; Google: one row per Calendar channel.
- `POST /v1/reconcile/github` (activity) -> `{}`; the GitHub hooks are reconciled
  soon on a background thread (a new GitHub repo).
- `GET /v1/connections` -> `{key, connections}`; metadata only.
- `POST /v1/import {provider, kind, value}` (accounts-cli) -> `{connection, account,
  scopes, status}`; never echoes the value.
- `POST /v1/reconcile/google {account}` (activity) -> `{reconciling}`: the account's
  calendar list changed, so its Calendar channels are made again in the background.

Every token answer and refusal is a `grants` row with the peer pid, the executable's
base name, and the token's fingerprint, never the token. Same-user processes are
trusted by the platform's threat model: the peer identity labels the audit row, it
is not a defense. Logs carry fixed text only.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import socket
import socketserver
import stat
import struct
import sys
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import unquote

from nm_core.accounts import CLIENT_HEADER
from nm_core.google_api import GoogleUnavailable
from nm_core.sealed import KeyUnavailable, SealedOpenError, load_or_create_key

from . import (
    github,
    github_hooks,
    google,
    linear,
    linear_hooks,
    policy,
    slack_app,
    store,
)
from .errors import ImportRefused

_LOG = logging.getLogger("nm_core.accounts.broker")
KEYCHAIN_SERVICE = "dev.neenmachine.accounts"
KEYCHAIN_ACCOUNT = "token-store-key"
MAX_BODY = 64 * 1024
MAX_VALUE = 4096
# (provider, kind) a deploy import may store, and the module that checks and verifies it.
IMPORTS = {("linear", "api_key"): linear, ("github", "classic"): github}
# The credential kind each provider's token comes from.
TOKEN_KIND = {"linear": "api_key", "github": "classic"}
# Imports that set a provider up (an app or an OAuth client) rather than store
# one credential; each answers {connection, account, scopes, status}.
SETUP_IMPORTS = {
    ("slack", "config_refresh"): slack_app.import_config,
    ("google", "client"): google.import_client,
}
# Providers whose tokens are refreshed on demand: (key, connection) -> (token, expiry).
REFRESHED = {
    slack_app.PROVIDER: slack_app.access_token,
    google.PROVIDER: google.access_token,
}
# Providers whose webhook secrets have their own rows (activity): key -> rows.
WEBHOOK_SECRETS = {
    slack_app.PROVIDER: slack_app.webhook_secrets,
    google.PROVIDER: google.channel_secrets,
}


class Vault:
    """The master key, loaded once at startup (never on the event loop)."""

    def __init__(self, adapter=None) -> None:
        self._adapter = adapter
        self.key: bytes | None = None

    @property
    def state(self) -> str:
        return "ok" if self.key is not None else "key_unavailable"

    def load(self) -> str:
        try:
            self.key = load_or_create_key(
                KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, adapter=self._adapter
            )
        except KeyUnavailable:
            self.key = None
            _LOG.warning("accounts key unavailable; the broker answers unavailable")
        return self.state


class _Refusal(Exception):
    def __init__(self, status: int, code: str) -> None:
        self.status = status
        self.code = code


def _peer(sock: socket.socket) -> tuple[int | None, str | None]:
    """The peer's pid and executable base name, for the audit row only."""
    try:
        if sys.platform == "darwin":
            pid = struct.unpack("i", sock.getsockopt(0, 0x002, 4))[0]  # LOCAL_PEERPID
        else:
            pid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, 17, 12))[0]
    except OSError, struct.error:
        return None, None
    try:
        if sys.platform == "darwin":
            buffer = ctypes.create_string_buffer(4096)
            libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
            if libproc.proc_pidpath(pid, buffer, ctypes.sizeof(buffer)) <= 0:
                return pid, None
            path = buffer.value.decode(errors="replace")
        else:
            path = os.readlink(f"/proc/{pid}/exe")
    except OSError, AttributeError:
        return pid, None
    return pid, os.path.basename(path)[:128]


def _text(body: dict, name: str, *, required: bool = True) -> str | None:
    value = body.get(name)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value or len(value) > 256:
        raise _Refusal(400, "bad_request")
    return value


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 10
    server: _Server

    def log_message(self, format, *args) -> None:
        pass

    def do_GET(self) -> None:
        self._serve("GET")

    def do_POST(self) -> None:
        self._serve("POST")

    def _serve(self, method: str) -> None:
        self.close_connection = True
        try:
            status, payload = self._route(method)
        except _Refusal as refusal:
            status, payload = refusal.status, {"error": refusal.code}
        except Exception as exc:  # noqa: BLE001 - never let a request kill the server
            _LOG.error("broker request failed: %s", type(exc).__name__)
            status, payload = 500, {"error": "internal"}
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict:
        length = self.headers.get("Content-Length", "")
        if not length.isascii() or not length.isdecimal() or int(length) > MAX_BODY:
            raise _Refusal(400, "bad_request")
        try:
            body = json.loads(self.rfile.read(int(length)))
        except ValueError, RecursionError:
            raise _Refusal(400, "bad_request") from None
        if not isinstance(body, dict):
            raise _Refusal(400, "bad_request")
        return body

    def _route(self, method: str) -> tuple[int, dict]:
        path = self.path
        client = self.headers.get(CLIENT_HEADER, "")
        if method == "POST" and path == "/v1/token":
            return self._token(self._body())
        if method == "POST" and path == "/v1/import":
            return self._import(client, self._body())
        if method == "GET" and path == "/v1/connections":
            if client not in policy.CLIENTS:
                raise _Refusal(403, "forbidden")
            return 200, {
                "key": self.server.vault.state,
                "connections": google.with_push(store.list_connections()),
            }
        if method == "POST" and path == "/v1/reconcile/google":
            return self._reconcile_google(client, self._body())
        prefix = "/v1/webhook-secrets/"
        if method == "GET" and path.startswith(prefix):
            return self._webhook_secrets(client, unquote(path.removeprefix(prefix)))
        if method == "POST" and path == "/v1/reconcile/github":
            self._body()
            if client not in policy.RECONCILE:
                raise _Refusal(403, "forbidden")
            github_hooks.request(self.server.vault)
            return 200, {}
        raise _Refusal(404, "not_found")

    def _audit(self, **fields) -> None:
        pid, executable = self.server.peer(self.connection)
        store.record_grant(peer_pid=pid, executable=executable, **fields)

    def _token(self, body: dict) -> tuple[int, dict]:
        if set(body) - {"client", "provider", "purpose", "account"}:
            raise _Refusal(400, "bad_request")
        client = _text(body, "client")
        provider = _text(body, "provider")
        purpose = _text(body, "purpose")
        account = _text(body, "account", required=False)
        audit = {
            "client": client,
            "provider": provider,
            "purpose": purpose,
            "account": account,
        }
        key = self.server.vault.key
        try:
            if not policy.may_take_token(client, provider, purpose):
                raise _Refusal(403, "forbidden")
            if key is None:
                raise _Refusal(503, "unavailable")
            try:
                connection = store.select_connection(provider, account)
                refreshed = REFRESHED.get(provider)
                if refreshed is not None:
                    token, expires_at = refreshed(key, connection)
                else:
                    token = store.open_secret(key, connection, TOKEN_KIND[provider])
                    expires_at = connection.expires_at
            except slack_app.TokenUnavailable, GoogleUnavailable:
                raise _Refusal(503, "unavailable") from None
            except store.NotConnected, KeyError:
                raise _Refusal(404, "not_connected") from None
            except store.Ambiguous:
                raise _Refusal(409, "ambiguous_account") from None
            except SealedOpenError:
                # A secret sealed under another key (a restored database on a new
                # host) or a damaged row: the caller fails closed, the row is audited.
                _LOG.warning("broker could not open a sealed secret")
                raise _Refusal(503, "unavailable") from None
        except _Refusal as refusal:
            self._audit(**audit, outcome=refusal.code)
            raise
        self._audit(
            **audit | {"account": connection.account},
            connection_id=connection.id,
            outcome="granted",
            token=token,
        )
        return 200, {
            "access_token": token,
            "expires_at": expires_at,
            "scopes": list(connection.scopes),
            "account": connection.account,
        }

    def _webhook_secrets(self, client: str, provider: str) -> tuple[int, dict]:
        audit = {
            "client": client or "-",
            "provider": provider[:64],
            "purpose": "webhook_secrets",
        }
        try:
            if client not in policy.WEBHOOK_SECRETS or provider not in policy.PROVIDERS:
                raise _Refusal(403, "forbidden")
            if self.server.vault.key is None:
                raise _Refusal(503, "unavailable")
        except _Refusal as refusal:
            self._audit(**audit, outcome=refusal.code)
            raise
        # Slack and Google have their own rows; every other provider gives each
        # connection's webhook secret (GitHub hooks).
        reader = WEBHOOK_SECRETS.get(
            provider, lambda key: store.webhook_secrets(key, provider)
        )
        try:
            rows = reader(self.server.vault.key)
        except SealedOpenError:
            _LOG.warning("broker could not open a sealed secret")
            self._audit(**audit, outcome="unavailable")
            raise _Refusal(503, "unavailable") from None
        self._audit(**audit, outcome="granted")
        return 200, {"secrets": rows}

    def _reconcile_google(self, client: str, body: dict) -> tuple[int, dict]:
        if client not in policy.RECONCILE:
            raise _Refusal(403, "forbidden")
        if set(body) != {"account"}:
            raise _Refusal(400, "bad_request")
        account = _text(body, "account")
        key = self.server.vault.key
        if key is None:
            raise _Refusal(503, "unavailable")
        threading.Thread(
            target=google.reconcile_account,
            args=(key, account),
            name="accounts-google-reconcile",
            daemon=True,
        ).start()
        return 200, {"reconciling": True}

    def _import(self, client: str, body: dict) -> tuple[int, dict]:
        if set(body) != {"provider", "kind", "value"}:
            raise _Refusal(400, "bad_request")
        provider = _text(body, "provider")
        kind = _text(body, "kind")
        value = body["value"]
        audit = {"client": client or "-", "provider": provider, "purpose": "import"}
        try:
            if client not in policy.IMPORT:
                raise _Refusal(403, "forbidden")
            importer = IMPORTS.get((provider, kind))
            setup = SETUP_IMPORTS.get((provider, kind))
            if importer is None and setup is None:
                raise _Refusal(422, "unsupported_kind")
            if (
                not isinstance(value, str)
                or len(value) > MAX_VALUE
                or not value.isprintable()
            ):
                raise _Refusal(422, "invalid_shape")
            key = self.server.vault.key
            if key is None:
                raise _Refusal(503, "unavailable")
            try:
                if setup is not None:
                    done = setup(key, value)
                else:
                    importer.check_shape(value)
                    found = importer.identify(value)
            except ImportRefused as refused:
                raise _Refusal(422, refused.code) from None
        except _Refusal as refusal:
            self._audit(**audit, outcome=refusal.code)
            raise
        if setup is not None:
            self._audit(
                **audit | {"account": done["account"]},
                connection_id=done["connection"],
                outcome="imported",
            )
            return 200, done
        saved = store.save_connection(
            key, provider=provider, secrets_by_kind={kind: value}, **found
        )
        self._audit(
            **audit | {"account": saved["account"]},
            connection_id=saved["id"],
            outcome="imported",
        )
        if provider == "github":
            github_hooks.request(self.server.vault)
        elif provider == "linear":
            linear_hooks.request(self.server.vault)
        return 200, {
            "connection": saved["id"],
            "account": saved["account"],
            "scopes": saved["scopes"],
            "status": saved["status"],
        }


class _Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path: Path, vault: Vault, peer) -> None:
        self.vault = vault
        self.peer = peer
        super().__init__(str(path), _Handler)


class Broker:
    """Owns the socket file and the serving thread."""

    def __init__(self, path: Path, vault: Vault, *, peer=_peer) -> None:
        self.path = path
        self._vault = vault
        self._peer = peer
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.path.parent, 0o700)
        try:
            if stat.S_ISSOCK(os.lstat(self.path).st_mode):
                self.path.unlink()
        except FileNotFoundError:
            pass
        self._server = _Server(self.path, self._vault, self._peer)
        os.chmod(self.path, 0o600)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="accounts-broker", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        self._server = None
