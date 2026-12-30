"""The main-thread HTTP API under /agent/api.

Errors are `{code, detail, retryable?}`. Every route reads or writes only the
main conversation or, under /mcp-servers, the engine's MCP servers; legacy
conversations are read-only history.
"""

import asyncio
import json
import re
from functools import partial
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from nm_core.agent import socket_path
from nm_core.config import data_dir
from nm_core.db import DatabaseBusy
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
    model_validator,
)

from . import (
    audit,
    automations,
    code_flow,
    improvements,
    mcp_servers,
    personal_manager,
    watchers,
)
from .accounts import ACCOUNT_ID
from .context import ContextError, ContextRef
from .main_service import MainThreadService
from .main_thread import StopRefused
from .mcp_servers import SCOPE, AddServer, Revisioned, SetEnabled, check_target
from .memory import ENTRY_ID, KIND_KEY, REVISION, VERSION_ID, Memory
from .requests_view import MESSAGE_ID, Requests
from .watch_runner import ActivityUnavailable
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
                errors = exc.errors()
                if any(e["loc"][:2] == ("body", "context") for e in errors):
                    return _error(422, "context_invalid", "Invalid page context.")
                shape = [e["msg"] for e in errors if e["type"] == mcp_servers.SHAPE]
                if shape:
                    return _error(422, "invalid", shape[0])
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
            except personal_manager.PersonalManagerError as exc:
                return _error(_PERSONAL_STATUS[exc.code], exc.code, exc.detail)
            except DatabaseBusy as exc:
                return _error(
                    503,
                    "database_busy",
                    str(exc),
                    retryable=True,
                    headers={"Retry-After": "1"},
                )

        return route


router = APIRouter(prefix=API, route_class=MainRoute)


def service(request: Request) -> MainThreadService:
    return request.app.state.main_thread


class MainMessage(BaseModel):
    # The channel, thread and authority are the server's: extra keys are 422.
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1)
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


# Per-op (target_pattern, kind_pattern, needs_content, error_message).
_MEMORY_OP_FIELDS: dict[str, tuple[str | None, str | None, bool, str]] = {
    "accept": (ENTRY_ID, None, False, "Accept and resolve require an entry target."),
    "resolve": (ENTRY_ID, None, False, "Accept and resolve require an entry target."),
    "undo": (VERSION_ID, None, False, "Undo names a memory version."),
    "update": (ENTRY_ID, None, True, "Update requires an entry target and content."),
    "add": (None, KIND_KEY, True, "Add requires a kind and content."),
}
_MEMORY_CONTENT_MAX_CHARS = 64 * 1024


class MemoryChange(BaseModel):
    # accept, resolve, and update name an entry; undo names a log version;
    # add names a kind; add and update carry content.
    model_config = ConfigDict(extra="forbid")
    op: Literal["accept", "resolve", "undo", "add", "update"]
    revision: str = Field(pattern=f"^{REVISION}$")
    target: str | None = None
    kind: str | None = None
    content: str | None = Field(
        default=None, max_length=_MEMORY_CONTENT_MAX_CHARS, repr=False
    )

    @model_validator(mode="after")
    def fields_for_op(self):
        target_pat, kind_pat, needs_content, message = _MEMORY_OP_FIELDS[self.op]
        target_ok = (
            self.target is None
            if target_pat is None
            else self.target is not None and bool(re.fullmatch(target_pat, self.target))
        )
        kind_ok = (
            self.kind is None
            if kind_pat is None
            else self.kind is not None and bool(re.fullmatch(kind_pat, self.kind))
        )
        if not (target_ok and kind_ok and (self.content is not None) is needs_content):
            raise ValueError(message)
        return self


Id = Annotated[str, Path(min_length=1, max_length=64)]
Server = Annotated[str, Path(min_length=1, max_length=64)]
# Beside, not under, the agent MCP endpoint at /agent/api/mcp (tools.MCP_PATH).
MCP = "/mcp-servers"
EntryId = Annotated[str, Path(pattern=f"^{ENTRY_ID}$")]
VersionId = Annotated[str, Path(pattern=f"^{VERSION_ID}$")]
CompactionLimit = Annotated[int, Query(ge=1, le=100)]
MessageId = Annotated[str, Path(pattern=f"^{MESSAGE_ID}$")]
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
        body.text, str(body.delivery_id), body.context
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


@router.get("/main/search/{message_id}/context")
async def search_context(message_id: Id, request: Request):
    context = await service(request).search_context(message_id)
    if context is None:
        raise Problem(404, "not_found", "Message not found.")
    return context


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
    return await service(request).status()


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


# OAuth sign-in (NM-260 M3): web routes only, never an agent tool. The start
# reply is the one response that carries the authorization URL.
def sign_in(request: Request) -> mcp_servers.McpSignIn:
    return request.app.state.mcp_sign_in


@router.get(MCP + "/sign-in")
async def mcp_sign_in_status(request: Request):
    return await sign_in(request).status()


@router.post(MCP + "/{name}/sign-in", status_code=202)
async def mcp_sign_in_start(name: Server, body: Revisioned, request: Request):
    check_target(name)
    return await sign_in(request).start(name, body.revision)


@router.post(MCP + "/{name}/sign-in/callback", status_code=202)
async def mcp_sign_in_callback(name: Server, body: LoginCallback, request: Request):
    check_target(name)
    return await sign_in(request).complete(name, body.callback_url)


@router.delete(MCP + "/{name}/sign-in")
async def mcp_sign_in_cancel(name: Server, request: Request):
    check_target(name)
    return await sign_in(request).cancel(name)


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
    return await memory(request).change(
        body.op,
        body.revision,
        body.target,
        kind=body.kind,
        content=body.content,
    )


@router.get("/memory/prompt")
async def memory_prompt(request: Request):
    return await memory(request).prompt()


@router.get("/memory/compactions")
async def memory_compactions(request: Request, limit: CompactionLimit = 50):
    return await memory(request).compactions(limit)


def requests_view(request: Request) -> Requests:
    return request.app.state.requests


@router.get("/requests")
async def requests_overview(request: Request):
    return await requests_view(request).overview()


@router.get("/requests/inbox/{message_id}")
async def requests_inbox_detail(message_id: MessageId, request: Request):
    return await requests_view(request).inbox_detail(message_id)


# Watchers: reads for the agent (registry `watch.*`) and the web view. The
# agent writes through nm_write host actions (`watch_tools`); the operator
# writes through the routes below, audited the same way with actor `operator`.
WatcherId = Annotated[str, Path(pattern=r"^[1-9][0-9]{0,17}$")]
HitLimit = Annotated[int, Query(ge=1, le=200)]
HitBefore = Annotated[int | None, Query(ge=1, le=2**63 - 1)]
Version = Annotated[int, Query(ge=1, le=2**63 - 1)]
DRY_RUN = 50
# A full watcher spec is under 8 KiB of characters; JSON escapes can grow it.
MAX_WATCHER_BODY = 64 * 1024
_STORE_STATUS = {
    "invalid": 422,
    "limit": 409,
    "name_taken": 409,
    "not_found": 404,
    "conflict": 409,
}
_PERSONAL_STATUS = {
    "invalid_params": 422,
    "invalid_date": 422,
    "text_too_long": 422,
    "unsupported_control": 422,
    "prohibited_content": 422,
    "not_found": 404,
    "conflict": 409,
    "create_id_consumed": 410,
    "ambiguous_target": 409,
    "invalid_state": 409,
    "limit": 409,
}


def _page(rows, limit):
    return {
        "hits": rows,
        "next_before": rows[-1]["id"] if len(rows) == limit else None,
    }


async def _json(request: Request):
    """The JSON body, refused before parsing when over MAX_WATCHER_BODY."""
    size = request.headers.get("content-length", "")
    if size and (not size.isdigit() or int(size) > MAX_WATCHER_BODY):
        raise Problem(413, "too_large", "Request body is too large.")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_WATCHER_BODY:
            raise Problem(413, "too_large", "Request body is too large.")
    try:
        return json.loads(body)
    except ValueError:
        raise Problem(422, "invalid", "Invalid JSON.") from None


class _Target(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Annotated[int, Field(ge=1, le=2**63 - 1)]


class _Replace(_Target, watchers.Spec):
    pass


class _Pause(_Target):
    paused: bool


def _validated(model, value):
    try:
        return model.model_validate(value)
    except ValidationError as exc:
        raise Problem(422, "invalid", watchers.refusal(exc)) from None


async def _operator_write(
    request: Request, tool, summary, effect, *, read_after="the watcher"
):
    """Run one operator write with the agent writes' audit shape:
    `dispatched` commits before the effect, `result` after."""
    thread = service(request).thread
    id = uuid4().hex
    scope = (thread.conversation_id, "operator", "web")
    revision = service(request).revision

    def row(kind, text, result=None):
        return lambda db: audit.record(
            db,
            id,
            kind,
            scope,
            tool=tool,
            summary=text,
            revision=revision,
            result=result,
            actor="operator",
        )

    await thread._db(row("dispatched", summary), write=True)
    result = "unknown"
    try:
        value = await asyncio.to_thread(effect)
        result = "done"
        return {"deleted": True} if value is None else value
    except watchers.WatcherError as exc:
        result = "stale" if exc.code == "conflict" else "failed"
        raise Problem(_STORE_STATUS[exc.code], exc.code, str(exc)) from None
    except personal_manager.PersonalManagerError as exc:
        result = "stale" if exc.code == "conflict" else "failed"
        raise Problem(_PERSONAL_STATUS[exc.code], exc.code, exc.detail) from None
    except DatabaseBusy as exc:
        result = "failed"
        raise Problem(
            503,
            "database_busy",
            str(exc),
            metadata={"retryable": True},
            retry_after=1,
        ) from None
    finally:
        text = audit.result_summary(result, read_after)
        await thread._db(row("result", text, result), write=True)


@router.get("/watchers")
async def watcher_list(
    limit: Annotated[
        int, Query(ge=1, le=watchers.MAX_WATCHERS)
    ] = watchers.MAX_WATCHERS,
    offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
):
    """Watchers in id order, each with `last_hit_at` and `hits_24h`."""
    rows = await asyncio.to_thread(watchers.list_watchers, stats=True)
    return {"watchers": rows[offset : offset + limit], "total": len(rows)}


@router.post("/watchers", status_code=201)
async def watcher_create(request: Request):
    """The operator creates a watcher (`created_by=operator`)."""
    spec = _validated(watchers.Spec, await _json(request))
    return await _operator_write(
        request,
        "watch.create",
        f"Create watcher {spec.name} (operator)",
        partial(watchers.create, spec.model_dump(), created_by="operator"),
    )


@router.post("/watchers/test")
async def watcher_test(request: Request):
    """Dry run: which of the last DRY_RUN activity events a filter (never the
    judge) matches, with their id, kind, title, and time."""
    filter = _validated(watchers.Filter, await _json(request))
    activity = getattr(request.app.state, "activity", None)
    if activity is None:
        raise Problem(503, "unavailable", "No activity service.")
    try:
        events = await activity.latest(DRY_RUN)
    except ActivityUnavailable:
        raise Problem(503, "unavailable", "Activity is unavailable.") from None
    # Off the event loop: each search is bounded by the pattern guard, not
    # cancelable, and there can be hundreds of them.
    matched = await asyncio.to_thread(
        lambda: [e for e in events if watchers.matches(filter, e)]
    )
    return {
        "checked": len(events),
        "matched": [
            {k: e.get(k) for k in ("id", "kind", "title", "occurred_at")}
            for e in matched
        ],
    }


@router.get("/watchers/{id}")
async def watcher_get(id: WatcherId):
    try:
        return await asyncio.to_thread(watchers.get, int(id))
    except watchers.WatcherError:
        raise Problem(404, "not_found", "Watcher not found.") from None


@router.put("/watchers/{id}")
async def watcher_replace(id: WatcherId, request: Request):
    """The operator replaces name, filter, and judge at `version`."""
    value = _validated(_Replace, await _json(request))
    spec = value.model_dump(include={"name", "filter", "judge"})
    return await _operator_write(
        request,
        "watch.update",
        f"Update watcher {id} to {value.name} (operator)",
        partial(watchers.update, int(id), value.version, spec),
    )


@router.post("/watchers/{id}/pause")
async def watcher_pause(id: WatcherId, request: Request):
    """The operator pauses (`paused: true`) or resumes a watcher at `version`."""
    value = _validated(_Pause, await _json(request))
    verb = "Pause" if value.paused else "Resume"
    return await _operator_write(
        request,
        "watch.pause",
        f"{verb} watcher {id} (operator)",
        partial(watchers.pause, int(id), value.version, value.paused),
    )


@router.delete("/watchers/{id}")
async def watcher_delete(id: WatcherId, version: Version, request: Request):
    """The operator deletes a watcher at `version`; its hits stay."""
    return await _operator_write(
        request,
        "watch.delete",
        f"Delete watcher {id} (operator)",
        partial(watchers.delete, int(id), version),
    )


@router.get("/watchers/{id}/hits")
async def watcher_hits(id: WatcherId, limit: HitLimit = 50, before: HitBefore = None):
    """Hits of one watcher newest first; a deleted watcher's hits stay."""
    rows = await asyncio.to_thread(watchers.hits, int(id), before=before, limit=limit)
    return _page(rows, limit)


@router.get("/watch-hits")
async def watch_hits(limit: HitLimit = 50, before: HitBefore = None):
    """Recent hits of every watcher, newest first: the trace from activity
    event to main-thread event."""
    return _page(
        await asyncio.to_thread(watchers.hits, before=before, limit=limit), limit
    )


# Self-improvement read API (NM-265 S2): read-only review of corrections, inert
# proposals, saved batches, evidence, and append-only transitions.
ImprovementLimit = Annotated[int, Query(ge=1, le=improvements.MAX_PAGE_LIMIT)]
ImprovementBefore = Annotated[int | None, Query(ge=1, le=2**63 - 1)]
ProposalId = Annotated[str, Path(pattern=improvements.PROPOSAL_ID_PATTERN)]
BatchId = Annotated[str, Path(pattern=improvements.BATCH_ID_PATTERN)]


async def _improvement_read(fn, *args, **kwargs):
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except improvements.ImprovementError as exc:
        status_code = 404 if exc.code == "not_found" else 422
        raise Problem(status_code, exc.code, str(exc)) from None


@router.get("/improvements")
async def improvement_list(
    state: Annotated[improvements.ProposalState | None, Query()] = None,
    target_kind: Annotated[improvements.TargetKind | None, Query()] = None,
    limit: ImprovementLimit = 20,
    before: ImprovementBefore = None,
):
    """List improvement proposals newest first with filter counts and cursor."""
    return await _improvement_read(
        improvements.list_proposals,
        state=state,
        target_kind=target_kind,
        limit=limit,
        before=before,
    )


@router.get("/improvements/proposals/{id}")
async def improvement_get(
    id: ProposalId,
    request: Request,
    transitions_before: ImprovementBefore = None,
):
    """Read one improvement proposal with evidence, diff, batch, PR, and transitions.

    A code proposal also carries `code_flow_ready`: the live approval gate now
    (null for every other kind)."""
    detail = await _improvement_read(
        improvements.get_proposal, id, transitions_before=transitions_before
    )
    if detail is None:
        raise Problem(404, "not_found", "Improvement proposal not found.")
    detail["code_flow_ready"] = (
        await asyncio.to_thread(
            code_flow.gate_open, service(request).runner.code_flow_ready
        )
        if detail["target_kind"] == "code"
        else None
    )
    return detail


class ConfirmRollback(BaseModel):
    """The operator's confirmed rollback of the revision the page showed."""

    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1, le=2**63 - 1)
    confirm: StrictBool

    @model_validator(mode="after")
    def confirmed(self):
        if not self.confirm:
            raise ValueError("Confirmation required.")
        return self


_ROLLBACK_STATUS = {
    "not_found": 404,
    "unsupported_target_kind": 422,
    "invalid_params": 422,
    "invalid_library_target": 422,
    "content_hash_mismatch": 422,
    "packaged_read_only": 422,
    "invalid_document": 422,
    "secret_detected": 422,
    "protected_rules": 422,
    "library_busy": 503,
    "library_unsupported": 503,
    "library_unavailable": 503,
    "database_busy": 503,
}


@router.post("/improvements/proposals/{id}/rollback")
async def improvement_rollback(id: ProposalId, body: ConfirmRollback, request: Request):
    """Roll back an applied skill, role, or prompt proposal (operator, confirmed).

    It runs on its own short-lived engine connection, so it works while the
    resident agent is broken; audited like agent writes with actor `operator`.
    """
    thread = service(request).thread
    audit_id = uuid4().hex
    scope = (thread.conversation_id, "operator", "web")
    revision = service(request).revision

    def row(kind, text, result=None):
        return lambda db: audit.record(
            db,
            audit_id,
            kind,
            scope,
            tool="improvement.rollback",
            summary=text,
            revision=revision,
            result=result,
            actor="operator",
        )

    await thread._db(
        row("dispatched", "Roll back improvement proposal (operator)"), write=True
    )
    value = await audit.execute(
        partial(
            improvements.rollback_proposal,
            request.app.state.library,
            proposal_id=id,
            revision=body.revision,
            audit_id=audit_id,
            emit_activity=automations.emit_activity_event,
        ),
        lambda result: thread._db(
            row("result", audit.result_summary(result, "the proposal"), result),
            write=True,
        ),
    )
    code = value.get("error")
    if code:
        status_code = _ROLLBACK_STATUS.get(code, 409)
        raise Problem(
            status_code,
            code,
            value.get("detail") or "Rollback refused.",
            metadata={"retryable": status_code == 503},
        )
    return value


@router.get("/improvements/batches")
async def improvement_batches(
    limit: ImprovementLimit = 20, before: ImprovementBefore = None
):
    """List saved improvement review batches newest first."""
    return await _improvement_read(
        improvements.list_batches, limit=limit, before=before
    )


@router.get("/improvements/batches/{id}")
async def improvement_batch(id: BatchId):
    """Read the newest (`current`) or named improvement review batch."""
    batch = await _improvement_read(improvements.get_batch, id)
    if batch is None:
        raise Problem(404, "not_found", "Improvement batch not found.")
    return batch


@router.get("/improvements/review")
async def improvement_review_plan():
    """Read the host's selected evidence for the next draft."""
    return await _improvement_read(improvements.prepare_review)


@router.get("/improvements/prompt")
async def improvement_prompt(request: Request):
    """The live learned prompt part, exactly as a prompt proposal names it
    (`before_document` and `base_revision`, both null when it is empty)."""
    item = await request.app.state.library.read(
        improvements.PROMPT_KIND, improvements.PROMPT_TARGET
    )
    return {
        "target_kind": improvements.PROMPT_KIND,
        "target_name": improvements.PROMPT_TARGET,
        "before_document": item.document if item else None,
        "base_revision": item.revision if item else None,
    }


@router.get("/improvements/corrections")
async def improvement_corrections(
    state: Annotated[improvements.CorrectionState | None, Query()] = None,
    source: Annotated[improvements.Source | None, Query()] = None,
    area: Annotated[improvements.Area | None, Query()] = None,
    limit: ImprovementLimit = 20,
    before: ImprovementBefore = None,
):
    """List recorded improvement corrections newest first, bounded."""
    return await _improvement_read(
        improvements.list_corrections_page,
        state=state,
        source=source,
        area=area,
        limit=limit,
        before=before,
    )


# Personal manager (NM-267): thin HTTP adapters over `personal_manager`. All
# validation, CAS checks, and SQLite transactions live in that module; operator
# writes use fixed content-free audit summaries.
def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _no_nonfinite(_token):
    raise ValueError("non-finite JSON value")


async def _personal_body(request: Request, *, forbid_id: bool = False) -> dict:
    size = request.headers.get("content-length", "")
    if size and (not size.isdigit() or int(size) > MAX_WATCHER_BODY):
        raise Problem(413, "too_large", "Request body is too large.")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_WATCHER_BODY:
            raise Problem(413, "too_large", "Request body is too large.")
    try:
        value = json.loads(
            bytes(body).decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_no_nonfinite,
        )
    except ValueError, UnicodeDecodeError:
        raise Problem(422, "invalid_params", "Invalid JSON object.") from None
    if type(value) is not dict:
        raise Problem(422, "invalid_params", "Request body must be a JSON object.")
    if "op" in value or (forbid_id and "id" in value):
        raise personal_manager.PersonalManagerError(
            "invalid_params", "Unexpected field not in schema."
        )
    return value


def _query_int(raw: str | None, field: str) -> int | None:
    if raw is None:
        return None
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 19:
        raise personal_manager.PersonalManagerError(
            "invalid_params", f"{field} must be a non-negative integer."
        )
    return int(raw)


@router.get("/people")
async def people_list(
    q: str | None = None,
    limit: str | None = None,
    offset: str | None = None,
):
    req = {"op": "person.list"} | {
        k: v
        for k, v in (
            ("q", q),
            ("limit", _query_int(limit, "limit")),
            ("offset", _query_int(offset, "offset")),
        )
        if v is not None
    }
    return await asyncio.to_thread(
        personal_manager.http_query, req, max_limit=personal_manager.HTTP_MAX_LIST_LIMIT
    )


@router.get("/people/due")
async def people_due():
    return await asyncio.to_thread(personal_manager.due_soon)


@router.post("/people", status_code=201)
async def people_create(request: Request):
    body = await _personal_body(request)
    prepared = await asyncio.to_thread(
        personal_manager.prepare_http_change,
        {"op": "person.create", **body},
        source_channel="operator",
    )
    return await _operator_write(
        request,
        "person.create",
        "Create person record (operator)",
        partial(personal_manager.http_apply_change, prepared),
        read_after="person.list",
    )


@router.get("/people/{id}")
async def people_get(id: str):
    return await asyncio.to_thread(
        personal_manager.http_query, {"op": "person.get", "id": id}
    )


@router.patch("/people/{id}")
async def people_update(id: str, request: Request):
    body = await _personal_body(request, forbid_id=True)
    prepared = await asyncio.to_thread(
        personal_manager.prepare_http_change,
        {"op": "person.update", "id": id, **body},
        source_channel="operator",
    )
    return await _operator_write(
        request,
        "person.update",
        "Update person record (operator)",
        partial(personal_manager.http_apply_change, prepared),
        read_after="person.get",
    )


@router.delete("/people/{id}")
async def people_delete(
    id: str,
    request: Request,
    expected_version: str | None = None,
):
    prepared = personal_manager.prepare_change(
        {"op": "person.delete", "id": id},
        expected_version=_query_int(expected_version, "expected_version"),
        source_channel="operator",
    )
    return await _operator_write(
        request,
        "person.delete",
        "Delete person record (operator)",
        partial(personal_manager.apply_change, prepared),
        read_after="person.get",
    )


@router.get("/commitments")
async def commitments_list(
    person_id: str | None = None,
    person_name: str | None = None,
    status: str | None = None,
    direction: str | None = None,
    due_before: str | None = None,
    review_before: str | None = None,
    limit: str | None = None,
    offset: str | None = None,
):
    req = {"op": "commitment.list"} | {
        k: v
        for k, v in (
            ("person_id", person_id),
            ("person_name", person_name),
            ("status", status),
            ("direction", direction),
            ("due_before", due_before),
            ("review_before", review_before),
            ("limit", _query_int(limit, "limit")),
            ("offset", _query_int(offset, "offset")),
        )
        if v is not None
    }
    return await asyncio.to_thread(
        personal_manager.http_query, req, max_limit=personal_manager.HTTP_MAX_LIST_LIMIT
    )


@router.post("/commitments", status_code=201)
async def commitments_create(request: Request):
    body = await _personal_body(request)
    prepared = await asyncio.to_thread(
        personal_manager.prepare_http_change,
        {"op": "commitment.create", **body},
        source_channel="operator",
    )
    return await _operator_write(
        request,
        "commitment.create",
        "Create commitment record (operator)",
        partial(personal_manager.http_apply_change, prepared),
        read_after="commitment.list",
    )


@router.get("/commitments/{id}")
async def commitments_get(id: str):
    return await asyncio.to_thread(
        personal_manager.http_query, {"op": "commitment.get", "id": id}
    )


@router.patch("/commitments/{id}")
async def commitments_update(id: str, request: Request):
    body = await _personal_body(request, forbid_id=True)
    prepared = await asyncio.to_thread(
        personal_manager.prepare_http_change,
        {"op": "commitment.update", "id": id, **body},
        source_channel="operator",
    )
    return await _operator_write(
        request,
        "commitment.update",
        "Update commitment record (operator)",
        partial(personal_manager.http_apply_change, prepared),
        read_after="commitment.get",
    )


@router.post("/commitments/{id}/complete")
async def commitments_complete(id: str, request: Request):
    body = await _personal_body(request, forbid_id=True)
    prepared = personal_manager.prepare_change(
        {"op": "commitment.complete", "id": id, **body}, source_channel="operator"
    )
    return await _operator_write(
        request,
        "commitment.complete",
        "Complete commitment record (operator)",
        partial(personal_manager.http_apply_change, prepared),
        read_after="commitment.get",
    )


@router.delete("/commitments/{id}")
async def commitments_delete(
    id: str,
    request: Request,
    expected_version: str | None = None,
):
    prepared = personal_manager.prepare_change(
        {"op": "commitment.delete", "id": id},
        expected_version=_query_int(expected_version, "expected_version"),
        source_channel="operator",
    )
    return await _operator_write(
        request,
        "commitment.delete",
        "Delete commitment record (operator)",
        partial(personal_manager.apply_change, prepared),
        read_after="commitment.get",
    )
