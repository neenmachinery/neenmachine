"""The agent HTTP service. The inbox owns one resident zeta session."""

import asyncio
import random
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from nm_core.config import data_dir
from nm_core.manifest import discover
from nm_core.web import REPO_ROOT, install_guard
from pydantic import BaseModel, ConfigDict, Field

from .conversations import Conversations, key, message
from .tools import MCP_PATH, TOOLS, Tools
from .zeta_client import Client, Rejected, Unavailable, socket_path

API = "/agent/api"
DISCONNECTED = (Unavailable, Rejected, ValueError, KeyError, TypeError)


class Problem(Exception):
    def __init__(self, status, code, detail):
        self.status, self.code, self.detail = status, code, detail


def unavailable():
    return Problem(503, "engine_unavailable", "The agent engine is unavailable.")


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: str | None = Field(max_length=100)
    text: str = Field(min_length=1, max_length=8000)
    delivery_id: UUID


class Engine:
    def __init__(self, store, tools, path, revision):
        self.store, self.tools, self.path, self.revision = store, tools, path, revision
        self.lock = asyncio.Lock()
        self.client = None
        self.status = self._status("unavailable", "engine not connected")
        self.instance = None
        self.conversation = self.session = self.stream = self.delivery = None
        self.seq = self.assistant = 0

    def _status(self, state, reason):
        return {"engine": state, "reason": reason, "zeta_revision": self.revision}

    def set_status(self, state, reason=None):
        status = self._status(state, reason)
        if status != self.status:
            self.status = status
            for row in self.store.rows():
                self.store.emit(row["id"], "status", status)

    async def run(self):
        pause = 0.25
        while True:
            client = None
            try:
                self.set_status("connecting")
                client = await Client.connect(self.path)
                instance = await client.hello()
                self.instance = instance
                async with self.lock:
                    self.client = client
                    self.conversation = self.session = self.stream = self.delivery = (
                        None
                    )
                    rows = self.store.rows()
                    if rows:
                        row = next(
                            (row for row in rows if row["active_delivery"]), rows[0]
                        )
                        await self.attach(row["id"], row)
                    self.set_status("ready")
                pause = 0.25
                while (frame := await client.events.get()) is not None:
                    async with self.lock:
                        await self.event(frame)
                raise Unavailable("engine disconnected")
            except DISCONNECTED as exc:
                reason = (
                    str(exc)
                    if isinstance(exc, Unavailable)
                    else "engine session unavailable"
                )
                self.set_status("unavailable", reason)
            finally:
                self.client = None
                self.tools.binding = None
                if client:
                    await client.close()
            await asyncio.sleep(random.uniform(pause / 2, pause))
            pause = min(pause * 2, 8)

    async def attach(self, id, row=None):
        session = row["zeta_session"] if row else None
        bindings = self.tools.bind(id)
        if session:
            await self.client.call("resume", session_id=session, mcp_bindings=bindings)
        else:
            result = await self.client.call("new_session", mcp_bindings=bindings)
            session = result["session"]["session_id"]
        joined = await self.client.call(
            "session_history_and_subscribe", session_id=session
        )
        self.conversation, self.session = id, session
        self.stream = joined["replay"]["stream_id"]
        self.seq = joined["replay"]["history_seq"]
        self.delivery = row["active_delivery"] if row else None
        self.assistant = 0
        if self.delivery:
            outcome = await self.client.call(
                "delivery_status", delivery_id=self.delivery
            )
            reason = None
            if "delivered" in (outcome.get("status"), outcome.get("outcome")):
                self.store.confirm(self.delivery)
                reason = await self.replay(joined)
            restarted = row["engine_instance"] != self.instance
            if joined["status"]["state"] == "idle":
                self.store.idle(
                    id,
                    "Engine restarted before the turn finished."
                    if restarted and reason is None
                    else reason,
                )
                self.delivery = None
        return session

    async def replay(self, joined):
        # Only an active delivery can have unprojected rows: its completion and
        # preceding sequenced events are applied before a new delivery can start.
        pages = [joined["messages"]]
        before = joined.get("next_before")
        while before is not None and not any(
            m.get("delivery_id") == self.delivery for m in pages[-1]
        ):
            page = await self.client.call(
                "session_history",
                session_id=self.session,
                before=before,
                history_validator=joined["history_validator"],
            )
            pages.append(page["messages"])
            before = page.get("next_before")
        found = False
        error = None
        calls = {}
        for page in reversed(pages):
            for row in page:
                if row.get("delivery_id") == self.delivery:
                    found = True
                if not found:
                    continue
                if row.get("role") == "assistant":
                    self.reply(row)
                    for block in row.get("content", []):
                        if block.get("type") == "tool_use":
                            call = block.get("tool_call", block)
                            calls[call.get("id")] = call
                            self.tool(call, "running")
                elif result := row.get("tool_result"):
                    if call := calls.get(result.get("tool_call_id")):
                        self.tool(call, "error" if result.get("is_error") else "done")
                elif row.get("event") == "served_turn_end":
                    error = self.finish_reason(row.get("data", {}).get("reason"))
        return error

    async def event(self, frame):
        kind = frame.get("event")
        if kind == "server_closing":
            raise Unavailable("engine stopped")
        if not self.stream or frame.get("stream_id") != self.stream:
            return
        if kind == "replay_stream_ended" or frame.get("seq") != self.seq + 1:
            raise Unavailable("engine stream interrupted")
        self.seq += 1
        if not self.delivery:
            return
        id = self.conversation
        if kind == "user_message" and frame.get("delivery_id") == self.delivery:
            self.store.confirm(self.delivery)
        elif kind == "assistant_delta" and frame.get("kind") == "assistant":
            self.store.emit(
                id,
                "delta",
                {"message_key": self.assistant_id(), "text": frame["delta"][:8000]},
            )
        elif kind == "assistant_message":
            self.reply(frame["message"])
        elif kind == "assistant_reset":
            # The browser has no reset event. Reconnect clears transient text;
            # the atomic join then replays the current replacement reply.
            raise Unavailable("engine reply restarted")
        elif kind in ("tool_start", "tool_end"):
            status = (
                "running"
                if kind == "tool_start"
                else "error"
                if frame.get("tool_result", {}).get("is_error")
                else "done"
            )
            self.tool(frame["tool_call"], status)
        elif kind == "approval_request":
            await self.client.call("deny", request_id=frame["request_id"])
        elif kind in ("error", "turn_aborted", "agent_end"):
            self.store.idle(id, "The model turn failed." if kind == "error" else None)
            self.delivery = None

    def assistant_id(self):
        return key(self.delivery, "assistant", self.assistant)

    def reply(self, value):
        text = "".join(
            part["text"]
            for part in value.get("content", [])
            if part.get("type") == "text" and isinstance(part.get("text"), str)
        )[:64_000]
        if text:
            self.store.put(
                self.conversation, message(self.assistant_id(), "assistant", text)
            )
        self.assistant += 1

    def tool(self, call, state):
        name = call.get("name")
        call_id = call.get("id")
        if (
            not isinstance(name, str)
            or not isinstance(call_id, str)
            or name.removeprefix("nm__") not in TOOLS
        ):
            return
        id = key(self.delivery, "tool", call_id)
        summary = {
            "running": "Reading",
            "done": "Read complete",
            "error": "Read failed",
        }[state]
        tool = {
            "call_id": id,
            "name": name.removeprefix("nm__"),
            "status": state,
            "summary": summary,
        }
        self.store.put(self.conversation, message(id, "tool", "", tool=tool))

    @staticmethod
    def finish_reason(reason):
        return {
            "error": "The model turn failed.",
            "disconnect": "Engine disconnected before the turn finished.",
        }.get(reason)

    async def submit(self, body):
        delivery = str(body.delivery_id)
        async with self.lock:
            found = self.store.delivery(delivery)
            if found:
                id, value = found
                if body.conversation_id and body.conversation_id != id:
                    if not self.store.row(body.conversation_id):
                        raise Problem(404, "not_found", "Conversation not found.")
                    raise Problem(
                        409,
                        "delivery_conflict",
                        "Delivery belongs to a different conversation.",
                    )
                if value["text"] != body.text:
                    raise Problem(
                        409, "delivery_conflict", "Delivery already has different text."
                    )
                if value["state"] == "sent":
                    return id, value
            elif body.conversation_id is not None:
                id = body.conversation_id
                if self.store.row(id) is None:
                    raise Problem(404, "not_found", "Conversation not found.")
            else:
                rows = self.store.rows()
                id = rows[0]["id"] if rows else uuid4().hex
            if (
                self.status["engine"] != "ready"
                or not self.client
                or self.client.reader.done()
            ):
                if found:
                    return found
                raise unavailable()
            row = self.store.row(id)
            active = next(
                (
                    r["active_delivery"]
                    for r in self.store.rows()
                    if r["active_delivery"]
                ),
                None,
            )
            if active:
                if found and active == delivery:
                    return found
                raise Problem(409, "turn_running", "A turn is already running.")
            try:
                # Refresh the bearer before handing off a new turn. An attach
                # has no model turn side effect, so it is safe to retry.
                session = await self.attach(id, row)
            except DISCONNECTED:
                if self.client:
                    self.client.writer.close()
                if found:
                    return found
                raise unavailable() from None
            self.delivery, self.assistant = delivery, 0
            if found:
                self.store.running(id, delivery, self.instance)
            else:
                value = message(
                    uuid4().hex,
                    "user",
                    body.text,
                    delivery_id=delivery,
                    state="delivery_unknown",
                )
                self.store.start(id, session, value, self.instance)
            try:
                result = await self.client.call(
                    "send", session_id=session, text=body.text, delivery_id=delivery
                )
                if result.get("accepted") is True:
                    self.store.confirm(delivery)
                if result.get("duplicate"):
                    self.store.idle(id)
                    self.delivery = None
            except Rejected:
                self.store.idle(id, "The engine did not accept this message.")
                self.delivery = None
            except Unavailable:
                self.client.writer.close()
            return self.store.delivery(delivery)

    async def abort(self, id):
        async with self.lock:
            if id == self.conversation and self.delivery and self.client:
                try:
                    await self.client.call("abort", session_id=self.session)
                except DISCONNECTED:
                    pass


@asynccontextmanager
async def lifespan(app):
    store = Conversations()
    tools = Tools({m.name: m for m in discover(REPO_ROOT)})
    pin = REPO_ROOT / "zeta.rev"
    revision = pin.read_text().strip() if pin.exists() else None
    engine = Engine(store, tools, socket_path(data_dir()), revision)
    app.state.engine = engine
    task = asyncio.create_task(engine.run())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


app = FastAPI(lifespan=lifespan, openapi_url=None, redirect_slashes=False)
install_guard(
    app, "agent", env_keys=frozenset({"NM_ALLOWED_LOGINS", "NM_DATA_DIR", "NM_LOG_DIR"})
)


@app.middleware("http")
async def no_store(request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(Problem)
async def problem(_request, exc):
    return JSONResponse(
        {"error": exc.code, "detail": exc.detail}, status_code=exc.status
    )


@app.exception_handler(RequestValidationError)
async def invalid(_request, _exc):
    return JSONResponse(
        {"error": "invalid", "detail": "Invalid agent request."}, status_code=422
    )


@app.get("/agent/healthz")
async def healthz():
    return {"ok": True}


@app.get(API + "/status")
async def status():
    return app.state.engine.status


@app.get(API + "/conversations")
async def conversations():
    store = app.state.engine.store
    return {"conversations": [store.summary(row) for row in store.rows()]}


def require_conversation(id):
    store = app.state.engine.store
    if not store.row(id):
        raise Problem(404, "not_found", "Conversation not found.")
    return store


@app.get(API + "/conversations/{id}")
async def conversation(id: str):
    return require_conversation(id).detail(id)


@app.post(API + "/messages", status_code=202)
async def submit(body: Submission):
    id, value = await app.state.engine.submit(body)
    return {"conversation_id": id, "message": value}


@app.post(API + "/conversations/{id}/abort", status_code=202)
async def abort(id: str):
    require_conversation(id)
    await app.state.engine.abort(id)
    return {}


@app.get(API + "/conversations/{id}/events")
async def events(id: str, request: Request):
    store = require_conversation(id)
    cursor = request.headers.get("last-event-id", "0")
    if not cursor.isascii() or not cursor.isdecimal() or len(cursor) > 19:
        raise Problem(422, "invalid", "Invalid event cursor.")
    return StreamingResponse(
        store.events(id, int(cursor)), media_type="text/event-stream"
    )


@app.api_route(MCP_PATH, methods=["POST", "GET", "DELETE"])
async def mcp(request: Request):
    return await app.state.engine.tools.endpoint(request)
