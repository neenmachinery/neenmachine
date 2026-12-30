"""accounts: connections to outside providers, their sealed secrets, and the token broker.

The HTTP API under `/accounts/api` (tailnet, through Caddy) returns metadata only and
never takes a secret. Secrets enter through the broker socket (`bin/nm accounts-import`)
or an OAuth callback (Slack), whose tokens never reach the browser.
"""

import logging
import re
from asyncio import to_thread
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from nm_core.accounts import socket_path
from nm_core.manifest import load_manifest
from nm_core.scheduler import scheduled
from nm_core.web import install_guard

from . import broker, slack_app, slack_manifest, store

_LOG = logging.getLogger("nm_core.accounts")
manifest = load_manifest(Path(__file__).resolve().parents[2] / "service.toml")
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
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    await to_thread(store.initialize)
    await to_thread(slack_app.initialize)
    state = await to_thread(vault.load)
    _LOG.info("accounts startup: key=%s", state)
    service_broker = broker.Broker(socket_path(), vault)
    await to_thread(service_broker.start)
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
    return {
        "key": vault.state,
        "connections": await to_thread(store.list_connections),
        "setup": SETUP,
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


@app.delete(f"{manifest.route}/api/connections/{{connection_id}}", status_code=204)
async def disconnect(connection_id: str):
    if not _CONNECTION_ID.fullmatch(connection_id):
        raise HTTPException(404, "connection not found")
    found = await to_thread(store.find_connection, connection_id)
    if found is not None and found["provider"] == slack_app.PROVIDER:
        await to_thread(slack_app.disconnect, vault.key, connection_id)
    if not await to_thread(store.delete_connection, connection_id):
        raise HTTPException(404, "connection not found")
    _LOG.info("accounts connection removed")
    return Response(status_code=204)


@app.get(f"{manifest.route}/healthz")
def healthz():
    return {"status": "ok", "key": vault.state}
