"""The agent HTTP service. The inbox owns one resident zeta session."""

import asyncio
import hashlib
import os
from contextlib import asynccontextmanager
from typing import Annotated, Literal
from uuid import UUID

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from nm_core.agent import APPROVALS_ENV, DAILY_LIMITS, socket_path
from nm_core.config import data_dir
from nm_core.manifest import discover
from nm_core.web import REPO_ROOT, install_guard
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from . import context
from .accounts import ACCOUNT_ID
from .channels import Channels
from .context import ContextRef
from .conversations import DEFAULT_TITLE, Conversations
from .tools import MCP_PATH, Tools
from .zeta_client import Engine, Problem, not_found

API = "/agent/api"


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: str | None = Field(max_length=100)
    text: str = Field(min_length=1, max_length=8000)
    delivery_id: UUID
    context: ContextRef | None = None
    new_conversation: StrictBool = False

    @model_validator(mode="after")
    def validate_target(self):
        if self.new_conversation and self.conversation_id is not None:
            raise ValueError("A new conversation cannot have an existing ID.")
        return self


Title = Annotated[str, Field(min_length=1, max_length=200)]


class CreateConversation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Title = DEFAULT_TITLE


class PatchConversation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Title | None = None
    archived: StrictBool | None = None

    @model_validator(mode="after")
    def exactly_one(self):
        if len(self.model_fields_set) != 1 or (
            self.title is None and self.archived is None
        ):
            raise ValueError("Expected one conversation change.")
        return self


def _revision(pin):
    return pin.read_text().strip() if pin.exists() else None


class AccountTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: str = Field(min_length=1, max_length=100)


class ConfirmAccount(AccountTarget):
    account: str = Field(pattern=f"^{ACCOUNT_ID}$")
    confirm: StrictBool

    @model_validator(mode="after")
    def confirmed(self):
        if not self.confirm:
            raise ValueError("Confirmation required.")
        return self


Provider = Literal["claude", "codex"]
LOGIN = API + "/accounts/login/{provider}"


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


@asynccontextmanager
async def lifespan(app):
    store = await Conversations.open()
    tools = Tools({m.name: m for m in await asyncio.to_thread(discover, REPO_ROOT)})
    pin = REPO_ROOT / "zeta.rev"
    revision = await asyncio.to_thread(_revision, pin)
    engine = Engine(
        store,
        tools,
        socket_path(data_dir()),
        revision,
        os.environ.get("NM_AGENT_PROVIDER", "codex"),
    )
    app.state.engine = engine
    app.state.channels = Channels(engine)
    task = asyncio.create_task(engine.run())
    relay = asyncio.create_task(tools.relay.maintain())
    try:
        yield
    finally:
        task.cancel()
        relay.cancel()
        await asyncio.gather(task, relay, return_exceptions=True)


app = FastAPI(lifespan=lifespan, openapi_url=None, redirect_slashes=False)
install_guard(
    app,
    "agent",
    env_keys=frozenset(
        {
            "NM_ALLOWED_LOGINS",
            "NM_DATA_DIR",
            "NM_LOG_DIR",
            "NM_AGENT_PROVIDER",
            APPROVALS_ENV,
            *DAILY_LIMITS,
        }
    ),
)


@app.middleware("http")
async def no_store(request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(context.ContextError)
@app.exception_handler(Problem)
async def problem(_request, exc):
    return JSONResponse(
        {"error": exc.code, "detail": exc.detail, **getattr(exc, "metadata", {})},
        status_code=exc.status,
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(RequestValidationError)
async def invalid(request, exc):
    if request.url.path == API + "/messages" and any(
        e["loc"][:2] == ("body", "context") for e in exc.errors()
    ):
        return await problem(request, context.invalid())
    return JSONResponse(
        {"error": "invalid", "detail": "Invalid agent request."}, status_code=422
    )


@app.get("/agent/healthz")
async def healthz():
    return {"ok": True}


@app.get(API + "/status")
async def status(request: Request):
    return await app.state.engine.status_for(identity(request))


@app.get(API + "/accounts")
async def account_list():
    return await app.state.engine.accounts()


@app.post(API + "/accounts/switch")
async def account_switch(body: ConfirmAccount):
    return await app.state.engine.account_action(
        "account_switch", body.conversation_id, body.account
    )


@app.post(API + "/accounts/logout")
async def account_logout(body: ConfirmAccount):
    return await app.state.engine.account_action(
        "account_logout", body.conversation_id, body.account
    )


@app.post(API + "/accounts/usage/refresh")
async def account_refresh(body: AccountTarget):
    return await app.state.engine.account_action(
        "account_refresh", body.conversation_id
    )


@app.post(LOGIN, status_code=202)
async def login_start(provider: Provider, body: LoginStart):
    return await app.state.engine.login(
        "login_start", provider, **body.model_dump(exclude_none=True)
    )


@app.get(LOGIN)
async def login_status(provider: Provider):
    return await app.state.engine.login("login_status", provider)


@app.delete(LOGIN)
async def login_cancel(provider: Provider):
    return await app.state.engine.login("login_cancel", provider)


@app.post(LOGIN + "/callback", status_code=202)
async def login_callback(provider: Provider, body: LoginCallback):
    return await app.state.engine.login(
        "login_complete", provider, callback_url=body.callback_url
    )


@app.get(API + "/conversations")
async def conversations(
    archived: bool = False,
    q: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
):
    store = app.state.engine.store
    return {"conversations": await store.summaries(archived, q)}


@app.post(API + "/conversations", status_code=201)
async def create_conversation(body: CreateConversation):
    return await app.state.engine.store.create(body.title)


@app.patch(API + "/conversations/{id}")
async def patch_conversation(id: str, body: PatchConversation):
    row = await app.state.engine.store.patch(id, body.title, body.archived)
    if row is None:
        raise not_found()
    return row


async def require_conversation(id):
    store = app.state.engine.store
    if not await store.row(id):
        raise not_found()
    return store


@app.get(API + "/conversations/{id}")
async def conversation(id: str):
    detail = await app.state.engine.store.detail(id)
    if detail is None:
        raise not_found()
    return detail


def identity(request):
    values = request.headers.getlist("tailscale-user-login")
    login = values[0].strip().casefold() if len(values) == 1 else ""
    return hashlib.sha256(login.encode()).hexdigest() if login else None


@app.get(API + "/approvals")
async def approvals(state: Literal["pending"] = "pending"):
    engine = app.state.engine
    return {"approvals": await engine.store.pending() if engine.mode == "ask" else []}


@app.post(API + "/approvals/{id}/{decision}")
async def decide(id: str, decision: Literal["approve", "deny"], request: Request):
    return await app.state.engine.decide(id, decision, identity(request))


@app.get(API + "/conversations/{id}/audit")
async def audit(id: str):
    store = await require_conversation(id)
    return {"events": await store.audit(id)}


@app.post(API + "/messages", status_code=202)
async def submit(body: Submission, request: Request):
    id, value = await app.state.engine.submit(
        body.conversation_id,
        body.text,
        str(body.delivery_id),
        identity(request),
        body.context,
        new_conversation=body.new_conversation,
    )
    return {"conversation_id": id, "message": value}


@app.post(API + "/conversations/{id}/abort", status_code=202)
async def abort(id: str):
    await require_conversation(id)
    await app.state.engine.abort(id)
    return {}


@app.get(API + "/conversations/{id}/events")
async def events(id: str, request: Request):
    store = await require_conversation(id)
    cursor = request.headers.get("last-event-id", "0")
    if not cursor.isascii() or not cursor.isdecimal() or len(cursor) > 19:
        raise Problem(422, "invalid", "Invalid event cursor.")
    return StreamingResponse(
        store.events(id, int(cursor)), media_type="text/event-stream"
    )


@app.api_route(MCP_PATH, methods=["POST", "GET", "DELETE"])
async def mcp(request: Request):
    return await app.state.engine.tools.endpoint(request)
