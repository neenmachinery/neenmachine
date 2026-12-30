"""accounts: connections to outside providers, their sealed secrets, and the token broker.

The HTTP API under `/accounts/api` (tailnet, through Caddy) returns metadata only and
never takes a secret. Secrets enter through the broker socket (`bin/nm accounts-import`).
"""

import logging
import re
from asyncio import to_thread
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Response
from nm_core.accounts import socket_path
from nm_core.manifest import load_manifest
from nm_core.scheduler import scheduled
from nm_core.web import install_guard

from . import broker, github_hooks, store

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
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    await to_thread(store.initialize)
    state = await to_thread(vault.load)
    _LOG.info("accounts startup: key=%s", state)
    service_broker = broker.Broker(socket_path(), vault)
    await to_thread(service_broker.start)
    # Hooks are brought up to date at start (a deploy can change the code's events).
    github_hooks.request(vault)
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


def _disconnect(connection_id: str) -> bool:
    """Delete the hooks a GitHub connection made, then its row, with no reconcile
    between them. The hooks go best effort, so a GitHub outage never blocks a
    disconnect (a later import adopts any hook left behind, since ours are matched
    by URL)."""
    with github_hooks.run_lock:
        try:
            connection = store.get_connection(connection_id)
            if connection.provider == "github" and vault.key is not None:
                github_hooks.remove(vault.key, connection)
        except Exception as exc:  # noqa: BLE001 - the disconnect goes on
            _LOG.warning(
                "github hooks not removed on disconnect: %s", type(exc).__name__
            )
        return store.delete_connection(connection_id)


@app.delete(f"{manifest.route}/api/connections/{{connection_id}}", status_code=204)
async def disconnect(connection_id: str):
    if not _CONNECTION_ID.fullmatch(connection_id):
        raise HTTPException(404, "connection not found")
    if not await to_thread(_disconnect, connection_id):
        raise HTTPException(404, "connection not found")
    _LOG.info("accounts connection removed")
    return Response(status_code=204)


@app.post(f"{manifest.route}/api/connections/{{connection_id}}/webhook-secret")
async def rotate_webhook_secret(connection_id: str):
    """A new webhook secret; the old one is still accepted for 24 h while the
    reconcile this starts moves every hook to the new one."""
    if not _CONNECTION_ID.fullmatch(connection_id):
        raise HTTPException(404, "connection not found")
    if vault.key is None:
        raise HTTPException(503, "key unavailable")
    try:
        connection = await to_thread(store.get_connection, connection_id)
    except store.NotConnected:
        raise HTTPException(404, "connection not found") from None
    if connection.provider != "github":
        raise HTTPException(404, "connection has no webhooks")
    await to_thread(store.rotate_webhook_secret, vault.key, connection)
    github_hooks.request(vault)
    _LOG.info("github webhook secret rotated")
    return Response(status_code=204)


def reconcile_github() -> None:
    """Scheduled every 15 minutes (service.toml)."""
    github_hooks.reconcile_all(vault.key)


@app.get(f"{manifest.route}/healthz")
def healthz():
    return {"status": "ok", "key": vault.state}
