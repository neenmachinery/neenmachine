"""The main-thread HTTP API under /agent/api.

Errors are `{code, detail, retryable?}`. Every route reads or writes only the
main conversation or, under /mcp-servers, the engine's MCP servers; legacy
conversations are read-only history.
"""

import hashlib
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from nm_core.agent import socket_path
from nm_core.config import data_dir
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from . import mcp_servers
from .accounts import ACCOUNT_ID
from .context import ContextError, ContextRef
from .main_service import MainThreadService
from .main_thread import StopRefused
from .mcp_servers import SCOPE, AddServer, Revisioned, SetEnabled, check_target
from .zeta_client import Problem

API = "/agent/api"
LOGIN = "/accounts/login/{provider}"
STOP = {
    "not_queued": "Only a queued event can be cancelled.",
    "not_running": "Only the running event can be stopped.",
}


def _error(status, code, detail, *, retryable=None, headers=None):
    body = {"code": code, "detail": detail}
    if retryable is not None:
        body["retryable"] = retryable
    return JSONResponse(body, status_code=status, headers=headers)


class MainRoute(APIRoute):
    """Render every refusal of these routes in the main API error shape."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def route(request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                if any(e["loc"][:2] == ("body", "context") for e in exc.errors()):
                    return _error(422, "context_invalid", "Invalid page context.")
                return _error(422, "invalid", "Invalid agent request.")
            except Problem as exc:
                return _error(
                    exc.status,
                    exc.code,
                    exc.detail,
                    retryable=exc.metadata.get("retryable"),
                    headers=exc.headers,
                )
            except ContextError as exc:
                return _error(exc.status, exc.code, exc.detail)
            except StopRefused as exc:
                return _error(409, exc.code, STOP[exc.code])

        return route


router = APIRouter(prefix=API, route_class=MainRoute)


def service(request: Request) -> MainThreadService:
    return request.app.state.main_thread


def identity(request):
    """The authenticated Serve login, hashed; None without exactly one header."""
    values = request.headers.getlist("tailscale-user-login")
    login = values[0].strip().casefold() if len(values) == 1 else ""
    return hashlib.sha256(login.encode()).hexdigest() if login else None


class MainMessage(BaseModel):
    # The channel, thread and authority are the server's: extra keys are 422.
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=8000)
    delivery_id: UUID
    context: ContextRef | None = None


class ConfirmAccount(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: str = Field(pattern=f"^{ACCOUNT_ID}$")
    confirm: StrictBool

    @model_validator(mode="after")
    def confirmed(self):
        if not self.confirm:
            raise ValueError("Confirmation required.")
        return self


class LoginStart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: str | None = Field(default=None, min_length=1, max_length=140)


class LoginCallback(BaseModel):
    model_config = ConfigDict(extra="forbid")
    callback_url: str = Field(min_length=1, max_length=4096, repr=False)

    @model_validator(mode="after")
    def byte_limit(self):
        if len(self.callback_url.encode("utf-8", errors="surrogatepass")) > 4096:
            raise ValueError("Callback exceeds the limit.")
        return self


Id = Annotated[str, Path(min_length=1, max_length=64)]
Server = Annotated[str, Path(min_length=1, max_length=64)]
# Beside, not under, the agent MCP endpoint at /agent/api/mcp (tools.MCP_PATH).
MCP = "/mcp-servers"
Provider = Literal["claude", "codex"]


@router.get("/main")
async def snapshot(request: Request):
    return await service(request).snapshot()


@router.get("/main/events")
async def events(request: Request):
    cursor = request.headers.get("last-event-id", "0")
    if not cursor.isascii() or not cursor.isdecimal() or len(cursor) > 19:
        raise Problem(422, "invalid", "Invalid event cursor.")
    return StreamingResponse(
        service(request).events(int(cursor)), media_type="text/event-stream"
    )


@router.post("/main/messages", status_code=202)
async def submit(body: MainMessage, request: Request):
    return await service(request).submit_web(
        body.text, str(body.delivery_id), identity(request), body.context
    )


async def _stop(request, event_id, action):
    stop = getattr(service(request), action)
    # Q5: web is the trusted surface and may stop an event of any channel.
    if not await stop(event_id, channel="web"):
        raise Problem(404, "not_found", "Event not found.")
    return {}


@router.post("/main/queue/{event_id}/cancel", status_code=202)
async def cancel(event_id: Id, request: Request):
    return await _stop(request, event_id, "cancel")


@router.post("/main/queue/{event_id}/abort", status_code=202)
async def abort(event_id: Id, request: Request):
    return await _stop(request, event_id, "abort")


@router.get("/main/search")
async def search(
    request: Request, q: Annotated[str, Query(min_length=1, max_length=200)]
):
    return {"results": await service(request).search(q)}


@router.get("/main/steps/{message_id}")
async def step_detail(message_id: Id, request: Request):
    detail = await service(request).step_detail(message_id)
    if detail is None:
        raise Problem(404, "not_found", "Step not found.")
    return detail


@router.get("/history")
async def history(request: Request):
    return {"conversations": await service(request).history()}


@router.get("/history/{id}")
async def history_detail(id: Id, request: Request):
    detail = await service(request).history_detail(id)
    if detail is None:
        raise Problem(404, "not_found", "Conversation not found.")
    return detail


@router.get("/history/{id}/audit")
async def history_audit(id: Id, request: Request):
    events = await service(request).history_audit(id)
    if events is None:
        raise Problem(404, "not_found", "Conversation not found.")
    return {"events": events}


@router.get("/status")
async def status(request: Request):
    return await service(request).status(identity(request))


@router.get("/accounts")
async def account_list(request: Request):
    return await service(request).accounts()


@router.post("/accounts/switch")
async def account_switch(body: ConfirmAccount, request: Request):
    return await service(request).account_action("account_switch", body.account)


@router.post("/accounts/logout")
async def account_logout(body: ConfirmAccount, request: Request):
    return await service(request).account_action("account_logout", body.account)


@router.post("/accounts/usage/refresh")
async def account_refresh(request: Request):
    return await service(request).account_action("account_refresh")


@router.post(LOGIN, status_code=202)
async def login_start(provider: Provider, body: LoginStart, request: Request):
    return await service(request).login(
        "login_start", provider, **body.model_dump(exclude_none=True)
    )


@router.get(LOGIN)
async def login_status(provider: Provider, request: Request):
    return await service(request).login("login_status", provider)


@router.delete(LOGIN)
async def login_cancel(provider: Provider, request: Request):
    return await service(request).login("login_cancel", provider)


@router.post(LOGIN + "/callback", status_code=202)
async def login_callback(provider: Provider, body: LoginCallback, request: Request):
    return await service(request).login(
        "login_complete", provider, callback_url=body.callback_url
    )


def _engine():
    return socket_path(data_dir())


@router.get(MCP)
async def mcp_list():
    return await mcp_servers.read(_engine())


@router.post(MCP)
async def mcp_add(body: AddServer):
    check_target(body.name)
    return await mcp_servers.write(
        _engine(), "mcp_server_add", body.revision, body.mutation()
    )


@router.post(MCP + "/{name}/enabled")
async def mcp_enable(name: Server, body: SetEnabled):
    check_target(name)
    mutation = {"name": name, "scope": SCOPE, "enabled": body.enabled}
    return await mcp_servers.write(
        _engine(), "mcp_server_set_enabled", body.revision, mutation
    )


@router.post(MCP + "/{name}/remove")
async def mcp_remove(name: Server, body: Revisioned):
    check_target(name)
    mutation = {"name": name, "scope": SCOPE}
    return await mcp_servers.write(
        _engine(), "mcp_server_remove", body.revision, mutation
    )


@router.post(MCP + "/{name}/test")
async def mcp_test(name: Server, body: Revisioned):
    check_target(name)
    return await mcp_servers.run_test(_engine(), name, body.revision)


@router.post(MCP + "/{name}/logout")
async def mcp_logout(name: Server, body: Revisioned):
    check_target(name)
    return await mcp_servers.logout(_engine(), name, body.revision)
