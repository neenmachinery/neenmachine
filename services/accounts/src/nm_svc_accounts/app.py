"""accounts: connections to outside providers, their sealed secrets, and the token broker.

The HTTP API under `/accounts/api` (tailnet, through Caddy) returns metadata only and
never takes a secret. Secrets enter through the broker socket (`bin/nm accounts-import`)
or an OAuth callback (Slack, Google), whose tokens never reach the browser.
"""

import asyncio
import logging
import re
from asyncio import to_thread
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from nm_core.accounts import socket_path
from nm_core.google_api import GoogleUnavailable
from nm_core.manifest import load_manifest
from nm_core.scheduler import scheduled
from nm_core.web import install_guard

from . import (
    broker,
    github_hooks,
    google,
    linear_hooks,
    slack_app,
    slack_manifest,
    store,
)

_LOG = logging.getLogger("nm_core.accounts")
manifest = load_manifest(Path(__file__).resolve().parents[2] / "service.toml")
# The providers whose hooks accounts makes, each by its reconcile module.
HOOKS = {"github": github_hooks, "linear": linear_hooks}
vault = broker.Vault()
_CONNECTION_ID = re.compile(r"con_[0-9a-f]{16}")
# What the page shows for a provider with no connection: the one step that connects it.
SETUP = [
    {
        "provider": "github",
        "command": "bin/nm accounts-import github",
        "revoke": "GitHub > Settings > Developer settings > Personal access tokens",
    },
    {
        "provider": "linear",
        "command": "bin/nm accounts-import linear",
        "revoke": "Linear > Settings > Account > Security & access",
    },
    {
        "provider": "slack",
        "command": "bin/nm accounts-import slack-config",
        "revoke": "Slack > your profile > Settings > Apps, or api.slack.com/apps",
    },
    {
        "provider": "google",
        "command": "bin/nm accounts-import google-client",
        "revoke": "Google Account > Security > Your connections to third-party apps",
    },
]
# Background reconciles started by a callback; kept so they are not collected.
_tasks: set[asyncio.Task] = set()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await to_thread(store.initialize)
    await to_thread(google.initialize)
    state = await to_thread(vault.load)
    _LOG.info("accounts startup: key=%s", state)
    service_broker = broker.Broker(socket_path(), vault)
    await to_thread(service_broker.start)
    # Hooks are brought up to date at start (a deploy can change the code's events).
    for hooks in HOOKS.values():
        hooks.request(vault)
    try:
        async with scheduled(manifest):
            yield
    finally:
        await to_thread(service_broker.stop)


app = FastAPI(lifespan=lifespan, openapi_url=None, redirect_slashes=False)
install_guard(app, manifest.name)


@app.get(f"{manifest.route}/api/connections")
async def connections(response: Response):
    response.headers["Cache-Control"] = "no-store"
    listed = slack_app.with_missing_scopes(await to_thread(store.list_connections))
    return {
        "key": vault.state,
        "connections": await to_thread(google.with_push, listed),
        "setup": SETUP,
        "google": await to_thread(google.page_state),
    }


@app.post(f"{manifest.route}/api/connect/slack/{{connection_id}}")
async def connect_slack(connection_id: str, response: Response):
    """The Slack authorize URL for one workspace; the page navigates there."""
    response.headers["Cache-Control"] = "no-store"
    if not _CONNECTION_ID.fullmatch(connection_id):
        raise HTTPException(404, "connection not found")
    if vault.key is None:
        raise HTTPException(503, "the token store key is unavailable")
    try:
        url, cookie = await to_thread(slack_app.start, vault.key, connection_id)
    except store.NotConnected:
        raise HTTPException(404, "connection not found") from None
    except slack_app.OAuthFailed:
        raise HTTPException(
            409,
            "the Slack app is not made yet: run bin/nm accounts-import slack-config",
        ) from None
    except slack_manifest.NoOrigin:
        raise HTTPException(409, "NM_PAGES_ORIGIN is not set") from None
    response.set_cookie(
        slack_app.COOKIE,
        cookie,
        max_age=int(slack_app.STATE_TTL.total_seconds()),
        path=slack_manifest.CALLBACK_PATH,
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return {"authorize_url": url}


@app.post(f"{manifest.route}/api/connect/google")
async def connect_google(response: Response):
    """The Google authorize URL; the page navigates there (top level)."""
    response.headers["Cache-Control"] = "no-store"
    if vault.key is None:
        raise HTTPException(503, "the token store key is unavailable")
    try:
        url, cookie = await to_thread(google.start, vault.key)
    except google.NoClient:
        raise HTTPException(
            409, "no Google client yet: run bin/nm accounts-import google-client"
        ) from None
    except google.NoOrigin:
        raise HTTPException(409, "NM_PAGES_ORIGIN is not set") from None
    response.set_cookie(
        google.COOKIE,
        cookie,
        max_age=int(google.STATE_TTL.total_seconds()),
        path=google.CALLBACK_PATH,
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return {"authorize_url": url}


@app.get(slack_manifest.CALLBACK_PATH)
async def slack_callback(
    request: Request,
    state: str | None = None,
    code: str | None = None,
    error: str | None = None,
):
    """Slack's redirect after consent: connect, then 303 to the page. Neither the
    answer nor the redirect target carries a token or the code."""
    target = "/accounts?connected=slack"
    try:
        if vault.key is None:
            raise slack_app.OAuthFailed("key_unavailable")
        await to_thread(
            slack_app.finish,
            vault.key,
            state,
            request.cookies.get(slack_app.COOKIE),
            code,
            error,
        )
    except slack_app.OAuthFailed as failed:
        target = f"/accounts?error=slack_{failed.code}"
    except store.NotConnected:
        target = "/accounts?error=slack_disconnected"
    except slack_manifest.NoOrigin:
        target = "/accounts?error=slack_no_origin"
    redirect = RedirectResponse(target, status_code=303)
    redirect.delete_cookie(
        slack_app.COOKIE, path=slack_manifest.CALLBACK_PATH, secure=True, httponly=True
    )
    redirect.headers["Cache-Control"] = "no-store"
    redirect.headers["Referrer-Policy"] = "no-referrer"
    return redirect


@app.get(google.CALLBACK_PATH)
async def google_callback(
    request: Request,
    state: str | None = None,
    code: str | None = None,
    error: str | None = None,
):
    """Google's redirect after consent: connect, then 303 to the page. The answer
    and the redirect target never carry a token or the code."""
    target = "/accounts?connected=google"
    key = vault.key
    try:
        if key is None:
            raise google.OAuthFailed("key_unavailable")
        saved = await to_thread(
            google.finish,
            key,
            state,
            request.cookies.get(google.COOKIE),
            None if error else code,
        )
        if saved["status"] == google.MISSING_SCOPES:
            raise google.OAuthFailed(google.MISSING_SCOPES)
        task = asyncio.create_task(to_thread(google.reconcile, key, saved["id"]))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    except google.OAuthFailed as failed:
        target = f"/accounts?error=google_{failed.code}"
    except google.NoClient:
        target = "/accounts?error=google_no_client"
    except google.NoOrigin:
        target = "/accounts?error=google_no_origin"
    except GoogleUnavailable:
        target = "/accounts?error=google_unavailable"
    redirect = RedirectResponse(target, status_code=303)
    redirect.delete_cookie(
        google.COOKIE, path=google.CALLBACK_PATH, secure=True, httponly=True
    )
    redirect.headers["Cache-Control"] = "no-store"
    redirect.headers["Referrer-Policy"] = "no-referrer"
    return redirect


def _disconnect(connection_id: str) -> bool:
    """Delete the hooks a connection made, then its row, with no reconcile of its
    provider between them. The hooks go best effort, so a provider outage never
    blocks a disconnect (a later import adopts any hook left behind, since ours are
    matched by URL)."""
    connection = store.get_connection(connection_id)
    hooks = HOOKS.get(connection.provider) if connection is not None else None
    if hooks is None:
        return store.delete_connection(connection_id)
    with hooks.run_lock:
        try:
            if vault.key is not None:
                hooks.remove(vault.key, connection)
        except Exception as exc:  # noqa: BLE001 - the disconnect goes on
            _LOG.warning(
                "%s hooks not removed on disconnect: %s",
                connection.provider,
                type(exc).__name__,
            )
        return store.delete_connection(connection_id)


@app.delete(f"{manifest.route}/api/connections/{{connection_id}}")
async def disconnect(connection_id: str):
    """Delete a connection; `notice` is what the operator must still do, or None."""
    if not _CONNECTION_ID.fullmatch(connection_id):
        raise HTTPException(404, "connection not found")
    found = await to_thread(store.get_connection, connection_id)
    if found is None:
        raise HTTPException(404, "connection not found")
    notice = None
    if found.provider == slack_app.PROVIDER:
        # Deletes the row under the workspace's reconcile lock.
        notice = await to_thread(slack_app.disconnect, vault.key, connection_id)
    else:
        if found.provider == google.PROVIDER:
            await to_thread(google.disconnect, vault.key, connection_id)
        if not await to_thread(_disconnect, connection_id):
            raise HTTPException(404, "connection not found")
    _LOG.info("accounts connection removed")
    return {"notice": notice}


@app.post(f"{manifest.route}/api/connections/{{connection_id}}/webhook-secret")
async def rotate_webhook_secret(connection_id: str):
    """A new webhook secret; the old one is still accepted for 24 h while the
    reconcile this starts moves every hook to the new one."""
    if not _CONNECTION_ID.fullmatch(connection_id):
        raise HTTPException(404, "connection not found")
    if vault.key is None:
        raise HTTPException(503, "key unavailable")
    connection = await to_thread(store.get_connection, connection_id)
    if connection is None:
        raise HTTPException(404, "connection not found")
    if connection.provider not in HOOKS:
        raise HTTPException(404, "connection has no webhooks")
    await to_thread(store.rotate_webhook_secret, vault.key, connection)
    HOOKS[connection.provider].request(vault)
    _LOG.info("%s webhook secret rotated", connection.provider)
    return Response(status_code=204)


def reconcile_github() -> None:
    """Scheduled every 15 minutes (service.toml)."""
    github_hooks.reconcile_all(vault.key)


def reconcile_linear() -> None:
    """Scheduled every 15 minutes (service.toml)."""
    linear_hooks.reconcile_all(vault.key)


@app.get(f"{manifest.route}/healthz")
def healthz():
    return {"status": "ok", "key": vault.state}
