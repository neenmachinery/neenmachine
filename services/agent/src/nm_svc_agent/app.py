"""The agent HTTP service. The inbox owns one resident zeta session."""

import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from nm_core.agent import socket_path
from nm_core.config import data_dir
from nm_core.manifest import LOOPBACK, discover
from nm_core.scheduler import scheduled
from nm_core.web import REPO_ROOT, install_guard
from nm_core.webhooks import WEBHOOK_PORT_ENV, webhook_port

from . import automations, fleet, improvements, personal_manager, redaction, watchers
from .imessage import API_KEY_ENV, ENABLED_ENV, LINE_ENV, SENDERS_ENV
from .main_api import router
from .main_service import MainThreadService
from .main_thread import MainThread
from .mcp_servers import McpSignIn
from .requests_view import Requests
from .tools import MCP_PATH, Tools
from .watch_runner import Activity, Judge, Runner, host_events
from .webhook import SECRET_ENV

_LOG = logging.getLogger("nm_core.agent.watch")


@asynccontextmanager
async def lifespan(app):
    await asyncio.to_thread(redaction.load)
    thread = await MainThread.open()
    manifests = {m.name: m for m in await asyncio.to_thread(discover, REPO_ROOT)}
    tools = Tools(manifests)
    await asyncio.to_thread(watchers.initialize)
    await asyncio.to_thread(automations.initialize)
    await asyncio.to_thread(personal_manager.initialize)
    await asyncio.to_thread(automations.install_builtins)
    await asyncio.to_thread(improvements.initialize)
    await asyncio.to_thread(fleet.initialize)
    revision = (await asyncio.to_thread((REPO_ROOT / "zeta.rev").read_text)).strip()
    service = await MainThreadService.open(
        thread, socket_path(data_dir()), tools=tools, revision=revision
    )
    app.state.main_thread = service
    app.state.memory = service.runner.memory
    # Short-lived controllers: the direct web rollback needs no healthy resident.
    app.state.library = service.runner.library
    app.state.requests = Requests(socket_path(data_dir()))
    app.state.mcp_sign_in = McpSignIn(socket_path(data_dir()))
    # The Linq webhook listener: its own loopback port, never behind Caddy. It
    # always binds, so the public ingress has a target even with the channel off.
    # A failed bind (None) leaves the API and the backstop poll running.
    webhooks = await service.imessage.webhooks.serve(LOOPBACK, webhook_port(os.environ))
    stop = asyncio.Event()
    task = asyncio.create_task(service.run(stop))
    channel = asyncio.create_task(service.imessage.run(stop))
    tasks = [task, channel, asyncio.create_task(automations.catch_up(stop))]
    # The watcher runner hands each hit to the main thread as a host event.
    activity = manifests.get("activity")
    app.state.activity = Activity(activity) if activity else None
    if activity is None:
        _LOG.warning("no activity service: the watcher runner does not run")
    else:
        runner = Runner(
            app.state.activity,
            host_events(service.enqueue_host_event),
            Judge.hosted(REPO_ROOT, data_dir()),
        )
        tasks.append(asyncio.create_task(runner.run(stop)))
    try:
        async with scheduled(manifests["agent"]):
            yield
    finally:
        if webhooks is not None:
            webhooks.close()
            webhooks.close_clients()
        stop.set()
        # The channel, the catch-up, and the runner can wait long on the
        # network or a judge.
        for waiting in tasks[1:]:
            waiting.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await app.state.mcp_sign_in.aclose()
        if webhooks is not None:
            await webhooks.wait_closed()


app = FastAPI(lifespan=lifespan, openapi_url=None, redirect_slashes=False)
install_guard(
    app,
    "agent",
    env_keys=frozenset(
        {
            "NM_ALLOWED_LOGINS",
            "NM_DATA_DIR",
            "NM_LOG_DIR",
            "NM_TZ",
            fleet.SOCKET_ENV,
            ENABLED_ENV,
            API_KEY_ENV,
            LINE_ENV,
            SENDERS_ENV,
            SECRET_ENV,
            WEBHOOK_PORT_ENV,
        }
    ),
)
app.include_router(router)


@app.middleware("http")
async def no_store(request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/agent/healthz")
async def healthz():
    return {"ok": True}


@app.api_route(MCP_PATH, methods=["POST", "GET", "DELETE"])
async def mcp(request: Request):
    return await request.app.state.main_thread.tools.endpoint(request)
