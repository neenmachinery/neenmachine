"""The main-thread HTTP API under /agent/api.

Errors are `{code, detail, retryable?}`. Every route reads or writes only the
main conversation; legacy conversations are read-only history.
"""

import hashlib
import re
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from .accounts import ACCOUNT_ID
from .context import ContextError, ContextRef
from .main_service import MainThreadService
from .main_thread import StopRefused
from .memory import ENTRY_ID, REVISION, VERSION_ID, Memory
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


class MemoryChange(BaseModel):
    # accept and resolve name an entry; undo names a log version.
    model_config = ConfigDict(extra="forbid")
    op: Literal["accept", "resolve", "undo"]
    revision: str = Field(pattern=f"^{REVISION}$")
    target: str = Field(pattern=f"^{ENTRY_ID}$")

    @model_validator(mode="after")
    def target_kind(self):
        if self.op == "undo" and not re.fullmatch(VERSION_ID, self.target):
            raise ValueError("Undo names a memory version.")
        return self


Id = Annotated[str, Path(min_length=1, max_length=64)]
EntryId = Annotated[str, Path(pattern=f"^{ENTRY_ID}$")]
VersionId = Annotated[str, Path(pattern=f"^{VERSION_ID}$")]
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


def memory(request: Request) -> Memory:
    return request.app.state.memory


@router.get("/memory")
async def memory_overview(request: Request):
    return await memory(request).overview()


@router.get("/memory/entries/{entry_id}")
async def memory_entry(entry_id: EntryId, request: Request):
    return await memory(request).entry(entry_id)


@router.get("/memory/log")
async def memory_log(request: Request):
    return await memory(request).log()


@router.get("/memory/log/{version_id}")
async def memory_version(version_id: VersionId, request: Request):
    return await memory(request).version(version_id)


@router.post("/memory/changes")
async def memory_change(body: MemoryChange, request: Request):
    return await memory(request).change(body.op, body.revision, body.target)


@router.get("/memory/prompt")
async def memory_prompt(request: Request):
    return await memory(request).prompt()
