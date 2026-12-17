"""The private zeta serve wire protocol. Never expose error bodies to callers."""

import asyncio
import json
import math
import os
import random
import re
import sqlite3
import stat
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from nm_core.agent import ACCOUNT_PROVIDERS, DAILY_LIMITS, approval_mode
from nm_core.db import DatabaseBusy

from . import accounts, context
from .approvals import Approvals
from .conversations import DEFAULT_TITLE, context_label, key, message, now
from .main_thread import ReplayTurn, ThreadInvariant
from .registry import RegistryError
from .tools import NM_DESCRIBE, NM_QUERY, NM_WRITE, selection

FEATURES = (
    "session_mcp_bindings",
    "delivery_id",
    "delivery_session_guard",
    "user_message_delivery_id",
    "multi_controller",
    "approval_reconnect",
    "approval_history",
    "approval_restart_reason",
    "mcp_management_v1",
    "turn_reconnect",
    "resume_attach",
    "session_replay_seq",
    "in_flight_replay",
    "served_turn_end",
    "account_list_idle_v1",
)


Z2_FEATURE = "notification_context_v1"
Z2_REGISTER = "notification_context_register"
Z2_CLAIM = "notification_context_claimed"


class Unavailable(Exception):
    def __init__(self, message, cause="stream_interrupted"):
        super().__init__(message)
        self.cause = cause


class Rejected(Exception):
    def __init__(self, error):
        super().__init__()
        code = error.get("code")
        self.code = code if type(code) is int else None
        self.data = error.get("data")
        data = error.get("data")
        code = data.get("code") if isinstance(data, dict) else None
        self.safe_code = code if isinstance(code, str) else None
        reason = data.get("reason") if isinstance(data, dict) else None
        self.callback_reason = (
            reason
            if self.code == -32602
            and reason in ("callback_url_invalid", "state_mismatch")
            else None
        )
        self.context_code = (
            data.get("code") if self.code == -32602 and isinstance(data, dict) else None
        )


class Client:
    def __init__(self, reader, writer):
        self.writer = writer
        self.requests = {}
        self.events = asyncio.Queue(maxsize=256)
        self.number = 0
        self.host_context = False
        self.capabilities = []
        self.reader = asyncio.create_task(self._read(reader))

    @classmethod
    async def connect(cls, path):
        try:
            parent, socket = await asyncio.to_thread(
                lambda: (path.parent.stat(), path.lstat())
            )
            if stat.S_IMODE(parent.st_mode) != 0o700:
                raise Unavailable(
                    "engine socket directory is not private", "socket_unavailable"
                )
            if not stat.S_ISSOCK(socket.st_mode):
                raise Unavailable("engine socket is invalid", "socket_unavailable")
            async with asyncio.timeout(2):
                return cls(*await asyncio.open_unix_connection(path, limit=2**20))
        except OSError, TimeoutError:
            raise Unavailable(
                "engine socket unavailable", "socket_unavailable"
            ) from None

    async def hello(self, mode, *, main_thread=False):
        required = (*FEATURES, Z2_FEATURE) if main_thread else FEATURES
        offered = (*required, context.FEATURE, accounts.CALLBACK)
        info = await self.call(
            "hello",
            protocol_version="1.2",
            features=offered,
        )
        caps = info.get("capabilities", {})
        if main_thread and (
            not isinstance(caps, dict)
            or not all(isinstance(feature, str) for feature in caps["features"])
        ):
            raise Unavailable("invalid capabilities", "z2_protocol")
        features = set(caps.get("features", []))
        version = info.get("protocol_version")
        if main_thread:
            requests = caps.get("requests")
            if (
                not isinstance(version, str)
                or not re.fullmatch(r"[0-9]{1,4}\.[0-9]{1,4}", version)
                or tuple(map(int, version.split("."))) < (1, 2)
                or not isinstance(requests, list)
                or not all(isinstance(item, str) for item in requests)
                or Z2_REGISTER not in requests
                or Z2_FEATURE not in features
            ):
                raise Unavailable(
                    "missing notification context contract", "z2_protocol"
                )
        enforce = mode == "ask"
        if (
            info.get("enforce_approvals") is not enforce
            or info.get("default_approval_mode") != "ask"
            or info.get("persistent_approval_grants_allowed") is not (not enforce)
        ):
            raise Unavailable(
                "engine approval policy does not match the configured mode",
                "policy_mismatch",
            )
        if (
            (not main_thread and version != "1.2")
            or not set(required) <= features
            or not isinstance(info.get("instance_id"), str)
        ):
            raise Unavailable(
                "engine capabilities do not match the pin", "protocol_mismatch"
            )
        listing = await self.call("mcp_server_list", scope="effective")
        if not any(
            item.get("name") == "nm"
            and item.get("scope") == "user"
            and item.get("enabled") is True
            and item.get("trusted") is True
            for item in listing.get("data", {}).get("items", [])
        ):
            raise Unavailable(
                "trusted agent MCP server is not configured", "mcp_unavailable"
            )
        self.capabilities = sorted(features.intersection(offered))
        self.host_context = context.FEATURE in self.capabilities
        return info["instance_id"]

    async def call(self, method, **params):
        if self.reader.done():
            raise Unavailable("engine disconnected")
        self.number += 1
        number = self.number
        future = asyncio.get_running_loop().create_future()
        self.requests[number] = future
        try:
            async with asyncio.timeout(15 if method != "hello" else 3):
                self.writer.write(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": number,
                            "method": method,
                            "params": params,
                        }
                    ).encode()
                    + b"\n"
                )
                await self.writer.drain()
                frame = await future
            if frame is None:
                raise Unavailable("engine disconnected")
            if "error" in frame:
                raise Rejected(frame["error"])
            result = frame.get("result")
            if not isinstance(result, dict):
                raise Unavailable("invalid engine reply")
            return result
        except OSError, TimeoutError:
            self.writer.close()
            raise Unavailable("engine did not respond") from None
        finally:
            self.requests.pop(number, None)

    async def _read(self, reader):
        try:
            while line := await reader.readline():
                frame = json.loads(line)
                if frame.get("method") == "event":
                    self.events.put_nowait(frame["params"])
                    # Let the consumer drain a burst already buffered by the socket.
                    if self.events.qsize() % 64 == 0:
                        await asyncio.sleep(0)
                elif (
                    future := self.requests.get(frame.get("id"))
                ) and not future.done():
                    future.set_result(frame)
        except (
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            OSError,
            asyncio.QueueFull,
        ):
            pass
        finally:
            self.writer.close()
            for future in self.requests.values():
                if not future.done():
                    future.set_result(None)
            if self.events.full():
                self.events.get_nowait()
            self.events.put_nowait(None)

    async def close(self):
        self.writer.close()
        self.reader.cancel()
        await asyncio.gather(self.reader, return_exceptions=True)
        try:
            async with asyncio.timeout(1):
                await self.writer.wait_closed()
        except OSError, TimeoutError:
            pass


async def probe(path, mode):
    client = await Client.connect(path)
    try:
        await client.hello(mode)
    finally:
        await client.close()


DISCONNECTED = (
    Unavailable,
    Rejected,
    DatabaseBusy,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
)


DECISION_STATE = {"approve": "approved", "deny": "denied"}


class Problem(Exception):
    def __init__(self, status, code, detail, *, metadata=None, retry_after=None):
        self.status, self.code, self.detail = status, code, detail
        self.metadata = metadata or {}
        self.headers = (
            {"Retry-After": str(retry_after)} if retry_after is not None else None
        )


def unavailable():
    return Problem(503, "engine_unavailable", "The agent engine is unavailable.")


def not_found():
    return Problem(404, "not_found", "Conversation not found.")


class Engine:
    def __init__(self, store, tools, path, revision, provider="codex"):
        self.store, self.tools, self.path, self.revision = store, tools, path, revision
        self.provider = provider
        self.lock = asyncio.Lock()
        self.approvals = Approvals(store, revision)
        self.tools.mutate = self.mutate
        self.rate = deque()
        self.client = None
        self.config_error = None
        self.last_reconnect_at = None
        self.daily_limits = None
        try:
            self.mode = approval_mode()
        except ValueError as exc:
            self.mode, self.config_error = None, str(exc)
        try:
            self.daily_limits = tuple(
                int(os.environ.get(key, default))
                for key, default in DAILY_LIMITS.items()
            )
            if min(self.daily_limits) <= 0:
                raise ValueError
        except ValueError:
            self.daily_limits = None
            self.config_error = "Daily limits must be positive integers."
        self.status = self._status(
            "unavailable",
            self.config_error or "engine not connected",
            "configuration_invalid" if self.config_error else "socket_unavailable",
        )
        self.instance = None
        self.restarted_turn = False
        self.conversation = self.session = self.stream = self.delivery = None
        self.seq = self.assistant = 0
        self.account_limited = False

    def _status(self, state, reason, cause=None):
        client = self.client if state == "ready" else None
        capabilities = client.capabilities if client else []
        return {
            "engine": state,
            "reason": reason,
            "zeta_revision": self.revision,
            "approval_mode": self.mode,
            "degraded_cause": cause,
            "protocol_version": "1.2" if client else None,
            "capabilities": capabilities,
            "login_callback": accounts.CALLBACK in capabilities,
            "last_reconnect_at": self.last_reconnect_at,
            "resident": {
                "controllers": int(client is not None),
                "controller_limit": 1,
                "sessions": int(client is not None and self.session is not None),
                "session_limit": 1,
            },
            "host_context": bool(
                state == "ready" and self.client and self.client.host_context
            ),
        }

    async def set_status(self, state, reason=None, cause=None):
        status = self._status(state, reason, cause)
        if status == self.status:
            return
        self.status = status
        try:
            rows = await self.store.rows()
        except DatabaseBusy:
            return
        for row in rows:
            await self.store.emit(row["id"], "status", status)

    async def run(self):
        await self.approvals.write(self.approvals.settle)
        if self.config_error:
            return
        pause = 0.25
        while True:
            try:
                await self.set_status("connecting")
                await self._connect_and_replay()
                pause = 0.25
                await self._consume_events()
            except DISCONNECTED as exc:
                reason = (
                    str(exc)
                    if isinstance(exc, Unavailable)
                    else "engine session unavailable"
                )
                await self.set_status(
                    "unavailable", reason, getattr(exc, "cause", "stream_interrupted")
                )
            finally:
                await self._disconnect()
            await asyncio.sleep(random.uniform(pause / 2, pause))
            pause = min(pause * 2, 8)

    async def _connect_and_replay(self):
        async with self.lock:
            assert self.client is None
            self.client = await Client.connect(self.path)
            self.instance = await self.client.hello(self.mode)
            self.conversation = self.session = self.stream = self.delivery = None
            rows = await self.store.rows()
            if rows:
                row = next((row for row in rows if row["active_delivery"]), None)
                if row:
                    await self.attach(row["id"], row)
            self.last_reconnect_at = max(self.last_reconnect_at or "", now())
            await self.set_status("ready")

    async def _consume_events(self):
        while (frame := await self.client.events.get()) is not None:
            async with self.lock:
                await self.event(frame)
        raise Unavailable("engine disconnected")

    async def _disconnect(self):
        async with self.lock:
            client, self.client = self.client, None
            self.tools.binding = None
            if client:
                await client.close()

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
        self.account_limited = False
        self.restarted_turn = bool(
            self.delivery and row["engine_instance"] != self.instance
        )
        if self.delivery:
            await self._restore_turn(joined)
        return session

    async def _restore_turn(self, joined):
        outcome = await self.client.call("delivery_status", delivery_id=self.delivery)
        reason = None
        if "delivered" in (outcome.get("status"), outcome.get("outcome")):
            await self.store.confirm(self.delivery)
            reason = await self.replay(joined)
        status = joined["status"]
        pending_approvals = status.get("pending_approvals", [])
        for pending in pending_approvals:
            request = pending.get("request_id")
            if self.mode == "auto":
                if isinstance(request, str) and not pending.get("resolution_pending"):
                    await self._deny(request)
            else:
                await self._proposal(pending, replay=True)
                if isinstance(request, str) and not pending.get("resolution_pending"):
                    await self._retry_decision(request)
        # An idle resumed session can still execute a pending tool on approval.
        if status["state"] == "idle" and (self.mode == "auto" or not pending_approvals):
            if self.restarted_turn and reason in (None, "disconnect", "restart"):
                reason = "restart"
            await self._finish_turn(reason)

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
        return await self._project_history(
            row for page in reversed(pages) for row in page
        )

    async def _project_history(self, rows):
        found = False
        reason = None
        calls = {}
        for row in rows:
            if row.get("delivery_id") == self.delivery:
                found = True
            if found:
                reason = await self._project_row(row, calls) or reason
        return reason

    async def _project_row(self, row, calls):
        if row.get("role") == "assistant":
            await self.reply(row)
            for block in row.get("content", []):
                if block.get("type") == "tool_use":
                    call = block.get("tool_call", block)
                    calls[call.get("id")] = call
                    await self.tool(call, "running")
        elif row.get("event") == "approval_request":
            await self._proposal(row, replay=True)
        elif row.get("event") == "approval_end":
            await self._resolution(row)
        elif result := row.get("tool_result"):
            if call := calls.get(result.get("tool_call_id")):
                await self.tool(call, "error" if result.get("is_error") else "done")
        elif row.get("event") == "account_limit":
            self.account_limited = True
        elif row.get("event") == "served_turn_end":
            return row.get("data", {}).get("reason")
        return None

    async def event(self, frame):
        kind = frame.get("event")
        if kind == "server_closing":
            raise Unavailable("engine stopped")
        if not self.stream or frame.get("stream_id") != self.stream:
            return
        if kind == "usage" and frame.get("seq") == self.seq:
            return
        if kind == "replay_stream_ended" or frame.get("seq") != self.seq + 1:
            raise Unavailable("engine stream interrupted")
        self.seq += 1
        if self.delivery:
            await self._turn_event(kind, frame)

    async def _turn_event(self, kind, frame):
        match kind:
            case "user_message" if frame.get("delivery_id") == self.delivery:
                await self.store.confirm(self.delivery)
            case "usage":
                value = frame.get("usage")
                if isinstance(value, dict):
                    counts = tuple(
                        value.get(key) for key in ("input_tokens", "output_tokens")
                    )
                    valid = tuple(
                        n if type(n) is int and 0 <= n <= 2**53 - 1 else 0
                        for n in counts
                    )
                    if any(valid):
                        await self.store.tokens(now()[:10], *valid)
            case "account_limit":
                self.account_limited = True
            case "assistant_delta" if frame.get("kind") == "assistant":
                await self.store.emit(
                    self.conversation,
                    "delta",
                    {"message_key": self.assistant_id(), "text": frame["delta"][:8000]},
                )
            case "assistant_message":
                await self.reply(frame["message"])
            case "assistant_reset":
                # Reconnect clears transient text and replays the replacement reply.
                raise Unavailable("engine reply restarted")
            case "tool_start":
                await self.tool(frame["tool_call"], "running")
            case "tool_end":
                state = (
                    "error" if frame.get("tool_result", {}).get("is_error") else "done"
                )
                await self.tool(frame["tool_call"], state)
            case "approval_request":
                await self._proposal(frame)
            case "approval_end":
                await self._resolution(frame)
            case "served_turn_end":
                await self._finish_turn(frame.get("reason"))
            case "error" | "turn_aborted" | "agent_end":
                await self._finish_turn(kind)

    def approval_id(self, request_id):
        return key(self.session, self.delivery, "approval", request_id)

    async def _deny(self, request):
        try:
            await self.client.call("deny", request_id=request, scope="once")
        except Rejected:
            pass

    async def _proposal(self, frame, *, replay=False):
        call, request_id = frame.get("tool_call", {}), frame.get("request_id")
        if not isinstance(request_id, str):
            return
        if self.mode != "ask":
            if not replay:
                await self._deny(request_id)
            return
        name, call_id = call.get("name"), call.get("id")
        try:
            if (
                name != f"nm__{NM_WRITE}"
                or not isinstance(call_id, str)
                or frame.get("delegated")
            ):
                raise ValueError
            action, params = selection(NM_WRITE, call.get("arguments"))
            validated = self.tools.registry.prepare_write(action, params)
        except ValueError:
            if not replay:
                await self._deny(request_id)
            return
        id = self.approval_id(request_id)
        view = {
            "id": id,
            "conversation_id": self.conversation,
            "call_id": key(self.delivery, "tool", call_id),
            "tool": validated.name,
            "state": "pending",
            "created_at": now(),
            "decided_at": None,
        } | validated.preview
        await self.store.propose(
            self.conversation,
            self._tool_message(view["call_id"], view["tool"], "running", id),
            self.approvals.proposal,
            view,
            self.session,
            request_id,
            self.delivery,
            validated.digest,
            validated.read_after,
        )

    async def _resolution(self, frame):
        data = frame.get("data", {})
        state = {"allow": "approved", "deny": "denied", "abort": "expired"}.get(
            data.get("decision")
        )
        if state == "expired" and (
            self.restarted_turn or data.get("reason") == "server_restarted"
        ):
            state = "engine_restarted"
        if state and isinstance(frame.get("request_id"), str):
            await self.approvals.write(
                self.approvals.resolve, self.approval_id(frame["request_id"]), state
            )

    async def _retry_decision(self, request):
        id = self.approval_id(request)
        # History was replayed first, so a known terminal decision is never resent.
        if decision := await self.approvals.pending_intent(id):
            await self._forward_decision(id, request, decision)

    async def _forward_decision(self, id, request, decision):
        result = await self.client.call(decision, request_id=request, scope="once")
        if (
            result.get("accepted") is not True
            or result.get("request_id") != request
            or result.get("decision") != decision
        ):
            raise Unavailable("invalid decision reply")
        return await self.approvals.write(
            self.approvals.resolve, id, DECISION_STATE[decision]
        )

    async def decide(self, id, decision, actor):
        async with self.lock:
            if self.mode != "ask":
                self._require_ready()
                raise Problem(
                    409, "not_pending", "Approval is not available for a decision."
                )
            if intent := await self.approvals.pending_intent(id):
                raise Problem(
                    409,
                    "decision_pending_delivery",
                    f"already {DECISION_STATE[intent]}; waiting to reach the engine",
                )
            self._require_ready()
            claim = asyncio.create_task(
                self.approvals.write(
                    self.approvals.intent,
                    id,
                    self.session,
                    self.delivery,
                    decision,
                    actor,
                )
            )
            try:
                request = await asyncio.shield(claim)
                if not request:
                    raise Problem(
                        409, "not_pending", "Approval is not available for a decision."
                    )
                return await self._forward_decision(id, request, decision)
            except asyncio.CancelledError:
                # The intent can still commit on the DB thread. Reconnect after it settles.
                try:
                    await asyncio.gather(claim, return_exceptions=True)
                finally:
                    self.client.writer.close()
                raise
            except (Rejected, Unavailable, DatabaseBusy) as exc:
                self.client.writer.close()
                if isinstance(exc, Rejected) and exc.code == -32006:
                    raise Problem(
                        409, "not_pending", "Approval is no longer pending."
                    ) from None
                raise unavailable() from None

    async def mutate(self, validated, headers):
        name = validated.name
        async with self.lock:
            if (
                not self.tools.valid(headers)
                or self.tools.binding[0] != self.conversation
                or not self.delivery
            ):
                return {"error": "approval_required"}
            if self.mode == "auto":
                if self.status["engine"] != "ready":
                    return {"error": "engine_unavailable"}
                id = uuid4().hex
                audit = (id, self.conversation, self.session, self.delivery, name)
                await self.approvals.write(
                    self.approvals.record_tool, *audit, "dispatched"
                )
            else:
                audit = None
                id = await self.approvals.write(
                    self.approvals.claim, self.conversation, name, validated.digest
                )
        if not id:
            if await self.approvals.unknown(self.conversation, name, validated.digest):
                return {"error": "outcome_unknown", "read_after": validated.read_after}
            return {"error": "approval_required"}
        result = "unknown"
        try:
            value = await asyncio.to_thread(
                self.tools.registry.execute_write, validated, id
            )
            code = value.get("error") if isinstance(value, dict) else None
            result = {
                None: "done",
                "conflict": "stale",
                "outcome_unknown": "unknown",
                "result_too_large": "unknown",
                "not_enrolled": "not_enrolled",
            }.get(code, "failed")
            return value
        finally:
            if audit:
                await self.approvals.write(
                    self.approvals.record_tool,
                    *audit,
                    "result",
                    result,
                    validated.read_after if result in {"unknown", "stale"} else None,
                )
            else:
                await self.approvals.write(self.approvals.result, id, result)

    def assistant_id(self):
        return key(self.delivery, "assistant", self.assistant)

    async def reply(self, value):
        text = "".join(
            part["text"]
            for part in value.get("content", [])
            if part.get("type") == "text" and isinstance(part.get("text"), str)
        )[:64_000]
        if text:
            await self.store.put(
                self.conversation, message(self.assistant_id(), "assistant", text)
            )
        self.assistant += 1

    async def tool(self, call, state):
        name = call.get("name")
        call_id = call.get("id")
        if not isinstance(name, str) or not isinstance(call_id, str):
            return
        id = key(self.delivery, "tool", call_id)
        outer = name.removeprefix("nm__") if name.startswith("nm__") else None
        registry = self.tools.registry
        try:
            selected, _ = selection(outer, call.get("arguments"))
        except RegistryError:
            selected = None
        if (
            outer == NM_WRITE
            and registry.is_write(selected)
            or outer == NM_QUERY
            and registry.is_query(selected)
        ):
            name = selected
        else:
            name = NM_DESCRIBE if outer == NM_DESCRIBE else None
        if state == "running":
            await self.approvals.write(
                self.approvals.record_tool,
                id,
                self.conversation,
                self.session,
                self.delivery,
                name or "unknown_tool",
                "tool",
            )
        if name is None:
            return
        approval_id = None
        if self.mode == "ask" and registry.is_write(name):
            approval_id = await self.approvals.for_call(self.conversation, id)
        if approval_id and state != "running":
            await self.approvals.write(self.approvals.tool_ended, approval_id)
        await self.store.put(
            self.conversation, self._tool_message(id, name, state, approval_id)
        )

    def _tool_message(self, id, name, state, approval_id):
        write = self.tools.registry.is_write(name)
        summary = {
            "running": (
                "Waiting for approval" if self.mode == "ask" else "Running action"
            )
            if write
            else "Reading",
            "done": "Action complete" if write else "Read complete",
            "error": "Action failed" if write else "Read failed",
        }[state]
        tool = {
            "call_id": id,
            "name": name,
            "approval_id": approval_id,
            "status": state,
            "summary": summary,
        }
        return message(id, "tool", "", tool=tool)

    async def _finish_turn(self, reason, *, rejected=None):
        error = {
            "error": "The model turn failed.",
            "rejected": "The engine did not accept this message.",
            "disconnect": "Engine disconnected before the turn finished.",
            "restart": "Engine restarted before the turn finished.",
        }.get(reason)
        notice = None
        if self.account_limited:
            error = "This account reached its current limit. Choose another account, then send again."
        elif reason in ("error", "rejected") and await self._no_account():
            error = f"no agent account. on the host, run: bin/nm agent-login {self.provider}"
            notice = message(key(self.delivery, "no_account"), "notice", error)
        await self.approvals.write(
            self.approvals.settle, self.conversation, self.delivery, reason == "restart"
        )
        await self.store.idle(
            self.conversation,
            error,
            notice,
            rejected=rejected,
            engine_rejected=self.delivery if reason == "rejected" else None,
        )
        self.delivery = None
        self.restarted_turn = False

    async def _no_account(self):
        # The pin can emit generic turn errors. Use its public account state,
        # never the provider's error body (or the account label).
        try:
            catalog = await self.client.call("account_list")
            accounts = catalog["data"]["accounts"]
            prefix = ACCOUNT_PROVIDERS[self.provider] + ":"
            return isinstance(accounts, list) and not any(
                row["account"].startswith(prefix) and row["available"] is True
                for row in accounts
            )
        except DISCONNECTED:
            return False

    async def _account_rpc(self, method, **params):
        try:
            return await self.client.call(method, **params)
        except Rejected as exc:
            if method == "login_complete" and exc.callback_reason:
                detail = (
                    "This URL is from a different sign-in. Paste the URL from this attempt."
                    if exc.callback_reason == "state_mismatch"
                    else "Paste the full URL from the browser after sign-in."
                )
                raise Problem(422, exc.callback_reason, detail) from None
            status, code, detail = {
                (-32602, None): (422, "invalid", "Invalid account or sign-in request."),
                (-32004, None): (409, "turn_running", "A turn is already running."),
                (-32005, "login_in_progress"): (
                    409,
                    "login_in_progress",
                    "Sign-in is already pending.",
                ),
                (-32005, "login_not_pending"): (
                    409,
                    "login_not_pending",
                    "This sign-in expired or is no longer pending. Start sign-in again.",
                ),
                (-32005, "login_callback_already_submitted"): (
                    409,
                    "login_callback_already_submitted",
                    "The callback was already submitted.",
                ),
                (-32008, "account_lock_timeout"): (
                    409,
                    "account_lock_timeout",
                    "The account is busy. Try again.",
                ),
                (-32005, None): (
                    409,
                    "account_unavailable",
                    "Account state is unavailable.",
                ),
            }.get(
                (exc.code, exc.safe_code),
                {
                    -32602: (422, "invalid", "Invalid account or sign-in request."),
                    -32004: (409, "turn_running", "A turn is already running."),
                    -32005: (
                        409,
                        "account_unavailable",
                        "Account state is unavailable.",
                    ),
                }.get(
                    exc.code,
                    (503, "engine_unavailable", "The agent engine is unavailable."),
                ),
            )
            raise Problem(status, code, detail) from None
        except DISCONNECTED:
            raise unavailable() from None

    async def _catalog(self):
        result = await self._account_rpc("account_list")
        revision = result.get("revision")
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision):
            raise unavailable()
        return revision, accounts.catalog(result["data"]["accounts"], self.conversation)

    async def accounts(self):
        async with self.lock:
            self._require_ready()
            try:
                revision, catalog = await self._catalog()
                result = await self._account_rpc("login_providers")
                return {
                    "revision": revision,
                    "resident_conversation_id": self.conversation,
                    "accounts": catalog,
                    "providers": [
                        {
                            "id": row["provider"],
                            "credentials_present": row.get("credentials_present")
                            is True,
                        }
                        for row in result["providers"]
                        if row.get("provider") in ACCOUNT_PROVIDERS
                    ],
                }
            except DISCONNECTED:
                raise unavailable() from None

    async def account_action(self, action, conversation, account=None):
        async with self.lock:
            row = await self.store.row(conversation)
            if row is None:
                raise not_found()
            self._require_ready()
            if await self._active_delivery():
                raise Problem(409, "turn_running", "A turn is already running.")
            if self.conversation != conversation:
                try:
                    session = await self.attach(conversation, row)
                except DISCONNECTED:
                    self.client.writer.close()
                    raise unavailable() from None
                if not row["zeta_session"]:
                    await self.store.bind_session(conversation, session)
            params = {"session_id": self.session}
            if account is not None:
                params["account"] = account
            try:
                result = await self._account_rpc(action, **params)
                if action == "account_refresh":
                    return {
                        "accounts": accounts.catalog(
                            result["accounts"], self.conversation
                        )
                    }
                _, catalog = await self._catalog()
                reply = {"account": account, "accounts": catalog}
                if action == "account_switch":
                    return {**reply, "replay": False}
                return {
                    **reply,
                    "message": "Account removed from this zeta installation.",
                }
            except DISCONNECTED:
                raise unavailable() from None

    async def login(self, action, provider, **params):
        async with self.lock:
            self._require_ready()
            if (
                action == "login_complete"
                and accounts.CALLBACK not in self.client.capabilities
            ):
                raise Problem(
                    409,
                    "login_callback_unsupported",
                    "Open the sign-in link in a browser on the agent host.",
                )
            try:
                # All login calls use the same controller until disconnect; a new
                # connection cannot submit a callback for the previous one.
                result = await self._account_rpc(action, provider=provider, **params)
                if action == "login_complete":
                    if result.get("state") != "pending":
                        raise unavailable()
                    return {"state": "pending"}
                return accounts.login_state(
                    result, starting=provider if action == "login_start" else None
                )
            except DISCONNECTED:
                raise unavailable() from None

    async def submit(
        self,
        conversation,
        text,
        delivery,
        actor=None,
        ref=None,
        *,
        new_conversation=False,
    ):
        async with self.lock:
            id, row, found, active = await self._admit(
                conversation, text, delivery, actor, ref, new_conversation
            )
            if found and found[1]["state"] == "sent":
                return found
            return await self._prepare_send(
                id,
                row,
                found,
                active,
                text,
                delivery,
                actor,
                ref,
                initial_title=DEFAULT_TITLE if new_conversation else "inbox",
            )

    async def _admit(self, conversation, text, delivery, actor, ref, new_conversation):
        found = await self.store.delivery(delivery)
        if found:
            id, value = found
            await self._check_retry(conversation, text, id, value, ref)
            if value["state"] == "sent":
                return id, None, found, None
        else:
            id = uuid4().hex if new_conversation else await self._target(conversation)
        row = await self.store.row(id)
        if not found and row and row["archived_at"]:
            raise Problem(409, "conversation_archived", "Conversation is archived.")
        self._require_ready()
        if ref and not self.client.host_context:
            raise Problem(
                409, "context_unsupported", "The engine does not support page context."
            )
        active = await self._active_delivery()
        if active and active != delivery:
            raise Problem(409, "turn_running", "A turn is already running.")
        if not found:
            await self._check_limits(actor)
        return id, row, found, active

    async def _active_delivery(self):
        return next(
            (
                row["active_delivery"]
                for row in await self.store.rows()
                if row["active_delivery"]
            ),
            None,
        )

    async def _prepare_send(
        self, id, row, found, active, text, delivery, actor, ref, *, initial_title
    ):
        snapshot = None
        if ref:
            snapshot = (
                await self.store.snapshot(found[1]["id"])
                if found
                else await asyncio.to_thread(context.resolve, self.tools.manifests, ref)
            )
        if not active:
            await self._begin_turn(
                id, row, text, delivery, found, snapshot, initial_title
            )
            if not found:
                self.rate.append((time.monotonic(), actor))
        fresh_context = snapshot is not None and found is None
        await self._send(
            text,
            delivery,
            snapshot,
            already_running=bool(active),
            fresh_context=fresh_context,
        )
        result = await self.store.delivery(delivery)
        if fresh_context and result[1]["state"] == "delivery_unknown":
            await self.store.emit(id, "message", result[1])
        return result

    def rate_snapshot(self, actor):
        at = time.monotonic()
        while self.rate and self.rate[0][0] <= at - 60:
            self.rate.popleft()
        entries = [stamp for stamp, identity in self.rate if identity == actor]
        wait = max(0, entries[0] + 60 - at) if len(entries) >= 20 else 0
        return {
            "used": len(entries),
            "limit": 20,
            "window_seconds": 60,
            "retry_after_seconds": math.ceil(wait),
        }, wait

    async def daily_snapshot(self, at):
        if self.daily_limits is None:
            return None
        day = at.date().isoformat()
        requests, inputs, outputs = await self.store.daily(day)
        reset = (
            at.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        ).isoformat()
        req_limit, tok_limit = self.daily_limits
        tokens = inputs + outputs
        return {
            "day": day,
            "requests": requests,
            "request_limit": req_limit,
            "tokens": tokens,
            "token_limit": tok_limit,
            "reset_at": reset,
            "blocked": requests >= req_limit or tokens >= tok_limit,
        }

    async def status_for(self, actor):
        facts = self._status(
            self.status["engine"],
            self.status["reason"],
            self.status["degraded_cause"],
        )
        return {
            **facts,
            "limits": {
                "rate": self.rate_snapshot(actor)[0],
                "daily": await self.daily_snapshot(datetime.now(UTC)),
            },
        }

    async def _check_limits(self, actor):
        rate, wait = self.rate_snapshot(actor)
        at = datetime.now(UTC)
        if wait:
            code = "rate_limited"
            raise Problem(
                429,
                code,
                "Wait before sending another message.",
                metadata={
                    "code": code,
                    "limit_kind": "rate",
                    "resets_at": (at + timedelta(seconds=wait)).isoformat(),
                },
                retry_after=rate["retry_after_seconds"],
            )
        daily = await self.daily_snapshot(at)
        if daily["blocked"]:
            code = "daily_limit_reached"
            kind = (
                "daily_requests"
                if daily["requests"] >= daily["request_limit"]
                else "daily_tokens"
            )
            reset = daily["reset_at"]
            raise Problem(
                429,
                code,
                "The daily agent limit has been reached.",
                metadata={
                    "code": code,
                    "limit_kind": kind,
                    "resets_at": reset,
                    "daily": daily,
                },
                retry_after=math.ceil(
                    (datetime.fromisoformat(reset) - at).total_seconds()
                ),
            )

    async def _check_retry(self, conversation, text, id, value, ref):
        if conversation and conversation != id:
            await self._target(conversation)
            raise Problem(
                409,
                "delivery_conflict",
                "Delivery belongs to a different conversation.",
            )
        if value["text"] != text:
            raise Problem(
                409, "delivery_conflict", "Delivery already has different text."
            )

        saved = value["context"]
        previous = (saved["kind"], saved["id"]) if saved else None
        if previous != ((ref.kind, ref.id) if ref else None):
            raise Problem(
                409, "delivery_conflict", "Delivery already has different context."
            )

    async def _target(self, conversation):
        if conversation is not None:
            if not await self.store.row(conversation):
                raise not_found()
            return conversation
        rows = await self.store.rows()
        return (
            next((row["id"] for row in rows if row["archived_at"] is None), None)
            or uuid4().hex
        )

    def _require_ready(self):
        if (
            self.status["engine"] != "ready"
            or not self.client
            or self.client.reader.done()
        ):
            raise unavailable()

    async def _begin_turn(
        self, id, row, text, delivery, found, snapshot, initial_title
    ):
        try:
            # Refresh the bearer before handing off a new turn.
            session = await self.attach(id, row)
        except DISCONNECTED:
            self.client.writer.close()
            raise unavailable() from None
        self.delivery, self.assistant = delivery, 0
        self.account_limited = False
        if found:
            await self.store.running(id, delivery, self.instance)
        else:
            value = message(
                uuid4().hex,
                "user",
                text,
                delivery_id=delivery,
                state="delivery_unknown",
                context=context_label(snapshot),
            )
            await self.store.start(
                id, session, value, self.instance, snapshot, initial_title
            )

    async def _send(self, text, delivery, snapshot, *, already_running, fresh_context):
        extra = {"host_context": snapshot} if snapshot else {}
        try:
            result = await self.client.call(
                "send",
                session_id=self.session,
                text=text,
                delivery_id=delivery,
                **extra,
            )
        except Rejected as exc:
            if snapshot and exc.context_code in (
                "host_context_invalid",
                "host_context_too_large",
            ):
                await self._finish_turn(
                    None, rejected=delivery if fresh_context else None
                )
                raise (
                    context.invalid()
                    if exc.context_code == "host_context_invalid"
                    else context.too_large()
                ) from None
            await self._finish_turn("rejected")
            return
        except Unavailable:
            self.client.writer.close()
            return
        if result.get("accepted") is True:
            await self.store.confirm(delivery)
        if result.get("duplicate") and not already_running:
            await self._finish_turn(None)

    async def abort(self, id):
        async with self.lock:
            if id == self.conversation and self.delivery and self.client:
                try:
                    await self.client.call("abort", session_id=self.session)
                except DISCONNECTED:
                    pass


def _z2_work(session, value):
    if not isinstance(value, dict) or set(value) != {"kind", "id"}:
        raise ValueError("invalid work")
    kind, id = value["kind"], value["id"]
    if isinstance(id, str):
        if kind == "background_task" and re.fullmatch(r"task-[0-9a-f]{12}", id):
            return kind, id
        if (
            kind == "child_run"
            and len(id.encode()) <= 256
            and id.startswith(session)
            and re.fullmatch(r"(?::[1-9][0-9]*){1,64}", id[len(session) :])
        ):
            return kind, id
    raise ValueError("invalid work")


def _z2_context(context_value):
    if not isinstance(context_value, dict) or not {"data"} <= set(context_value) <= {
        "data",
        "label",
    }:
        raise ValueError("invalid context keys")
    if "label" in context_value:
        label = context_value["label"]
        if (
            not isinstance(label, str)
            or not 1 <= len(label) <= 80
            or not label.isprintable()
        ):
            raise ValueError("invalid context label")
    count = 0

    def visit(node, depth):
        nonlocal count
        count += 1
        if count > 256:
            raise ValueError("context count")
        if type(node) is dict or type(node) is list:
            if depth == 8:
                raise ValueError("context depth")
            if type(node) is dict:
                for key, value in node.items():
                    if type(key) is not str or len(key.encode()) > 128:
                        raise ValueError("invalid context key")
                    visit(key, depth + 1)
                    visit(value, depth + 1)
            else:
                for value in node:
                    visit(value, depth + 1)
        elif type(node) is str:
            if len(node.encode()) > 4096:
                raise ValueError("context string too large")
        elif node is not None and type(node) not in (bool, int, float):
            raise ValueError("invalid context value")

    visit(context_value["data"], 0)
    encoded = json.dumps(
        context_value,
        allow_nan=False,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    if len(encoded.encode()) > 16384:
        raise ValueError("context too large")
    return encoded


def _z2_claims(session, data):
    """A malformed claim never contributes a route, even partially."""
    try:
        if (
            set(data) != {"items"}
            or not isinstance(data["items"], list)
            or not data["items"]
        ):
            return ()
        items = []
        for item in data["items"]:
            if set(item) != {"correlation_key", "work"}:
                return ()
            cause = item["correlation_key"]
            if (
                not isinstance(cause, str)
                or not cause
                or not cause.isprintable()
                or len(cause.encode()) > 256
            ):
                return ()
            items.append((cause, *_z2_work(session, item["work"])))
        return tuple(items) if len({item[1:] for item in items}) == len(items) else ()
    except TypeError, ValueError, KeyError:
        return ()


def _completed_turns(session, rows, cursor):
    """Read durable history, not provisional live assistant frames.

    A cursor ends at a served turn, so an incomplete suffix can be replayed
    together with all its ownership evidence after a reconnect.
    """
    turns, segment = [], []
    for row in rows:
        segment.append(row)
        if row.get("event") != "served_turn_end":
            continue
        end = row["data"]
        if end["reason"] not in ("completed", "error", "user_stop", "disconnect"):
            raise ThreadInvariant("invalid durable terminal")
        turn_id = end["turn_id"]
        if not isinstance(turn_id, str) or not turn_id:
            raise ThreadInvariant("invalid durable turn identity")
        deliveries, replies, claims, wakes = [], [], [], []
        unowned_input = False
        for index, entry in enumerate(segment[:-1]):
            event = entry.get("event")
            if event == "turn_start":
                if entry["data"]["turn_id"] != turn_id:
                    raise ThreadInvariant("history wake/terminal mismatch")
                wakes.append(entry["data"]["cause"])
            if event == Z2_CLAIM:
                if (
                    index == 0
                    or entry["id"] != segment[index - 1]["id"] + ":" + Z2_CLAIM
                ):
                    claims.append(())
                else:
                    claims.append(_z2_claims(session, entry.get("data")))
            if entry.get("role") == "user":
                if entry.get("delivery_id") is not None:
                    deliveries.append(entry["delivery_id"])
                else:
                    unowned_input = True
            if entry.get("role") == "assistant":
                text = "\n".join(
                    part["text"] for part in entry["content"] if part["type"] == "text"
                )
                if text:
                    replies.append((entry["id"], text))
        if len(deliveries) > 1 or len(wakes) > 1 or (wakes and deliveries):
            raise ThreadInvariant("ambiguous turn ownership")
        # A claim covers only matched staged notifications. If public history
        # cannot account for every admitted cause, never infer a partial route.
        wake_causes = wakes[0] if wakes else None
        correlated = ()
        if len(claims) == 1 and isinstance(wake_causes, list):
            kinds = {"child_run": "agent_completion", "background_task": "task_exited"}
            try:
                ids = [item["notification_id"] for item in wake_causes]
                if (
                    all(isinstance(id, str) and id for id in ids)
                    and len(set(ids)) == len(ids)
                    and sorted(item["kind"] for item in wake_causes)
                    == sorted(kinds[kind] for _, kind, _ in claims[0])
                ):
                    correlated = claims[0]
            except TypeError, KeyError:
                pass  # non-terminal or malformed wake causes are not routable
        turns.append(
            ReplayTurn(
                turn_id,
                end["reason"],
                deliveries[0] if deliveries else None,
                tuple(replies),
                correlated,
                bool(wakes or claims or unowned_input),
            )
        )
        cursor = row["id"]
        segment.clear()
    return (
        turns,
        cursor,
        bool(
            segment
            and any(
                row.get("delivery_id")
                or row.get("role") == "assistant"
                or row.get("event") in ("turn_start", Z2_CLAIM)
                for row in segment
            )
        ),
    )


class MainThreadRunner:
    """One dormant controller. A wake reconciles and drains until idle or blocked.

    No timer retries a blocked controller. The future composition owns explicit
    ingress/reconnect wakes and transport backoff. This runner never approves.
    """

    def __init__(self, thread, path):
        self.thread = thread
        self.path = path
        self.lock = asyncio.Lock()

    async def register_cause(self, event_id, *, work, context, ttl_seconds=None):
        """Stage an immutable local registration for the next controller wake."""
        session = (await self.thread.checkpoint())["session_id"]
        if not session:
            raise Unavailable("no durable session", "zeta_514_pending")
        kind, identity = _z2_work(session, work)
        if ttl_seconds is not None and (
            type(ttl_seconds) is not int or not 60 <= ttl_seconds <= 2592000
        ):
            raise ValueError("invalid ttl")
        return (
            await self.thread.stage_cause(
                event_id, session, kind, identity, _z2_context(context), ttl_seconds
            )
        )["correlation_key"]

    async def run(self):
        async with self.lock:
            client = None
            try:
                client = await Client.connect(self.path)
                await client.hello("ask", main_thread=True)
                await self._run_bound(client)
            except Unavailable as exc:
                await self.thread.block(exc.cause)
            except Rejected:
                await self.thread.block("engine_rejected")
            except (
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                DatabaseBusy,
                sqlite3.Error,
            ):
                await self.thread.block("reconciliation_invalid")
            finally:
                if client:
                    await client.close()

    @staticmethod
    def _require_late_correlation():
        # ZETA-515: replace only with the announced durable stage-first receipt
        # and its replay association. Current work_retired is not acceptance.
        raise Unavailable("late correlation unavailable", "zeta_515_pending")

    async def _run_bound(self, client):
        checkpoint = await self.thread.checkpoint()
        session = checkpoint["session_id"]
        if not session:
            # ZETA-514: operation_id is durable; no create/recover wire call yet.
            raise Unavailable("restart-safe create unavailable", "zeta_514_pending")
        result = await client.call("resume", session_id=session)
        if result["session"]["session_id"] != session:
            raise ThreadInvariant("resume changed session")
        await self.thread.phase("binding")
        retired = await self._register_pending(client, session)
        old_stream = None
        while True:
            # Every buffered frame here predates the next join. The authoritative
            # history snapshot replaces it, including any committed terminal.
            while not client.events.empty():
                frame = client.events.get_nowait()
                if frame is None or frame.get("event") == "server_closing":
                    raise Unavailable("subscription disconnected")
                if frame.get("event") == "approval_request":
                    raise Unavailable(
                        "approval projection is deferred", "approval_unsupported"
                    )
            active = await self.thread.active()
            outcome = await self._delivery_status(client, active) if active else None
            if outcome == "delivered" and active.state == "dispatching":
                await self.thread.transition(active.id, "running")
            if outcome == "unknown" and active.state == "running":
                raise ThreadInvariant("confirmed delivery disappeared")
            joined = await client.call(
                "session_history_and_subscribe", session_id=session
            )
            stream = joined["replay"]["stream_id"]
            if (
                not isinstance(stream, str)
                or not stream
                or stream == old_stream
                or joined["replay"]["history_seq"] != 0
            ):
                raise ThreadInvariant("invalid replay baseline")
            cursor = (await self.thread.checkpoint())["cursor"]
            rows = await self._history(client, session, joined, cursor)
            turns, next_cursor, incomplete = _completed_turns(session, rows, cursor)
            await self.thread.project(session, cursor, turns, next_cursor)
            status = joined["status"]
            if (
                status["state"] not in ("idle", "running", "tool")
                or status["pending_approvals"] != []
                or status["pending_approvals_truncated"] is not False
            ):
                raise ThreadInvariant("unsupported session status")
            if retired:
                raise Unavailable("work already staged", "zeta_515_pending")
            self._require_late_correlation()
            if status["state"] != "idle":
                if active and await self.thread.abort_requested(active.id):
                    # Current abort targets the foreground/session, not a delivery.
                    # A notification can take the foreground after our snapshot.
                    raise Unavailable(
                        "cannot prove abort target", "abort_target_unproven"
                    )
                await self._wait_for_turn(client, session, stream, old_stream)
                old_stream = stream
                continue
            if incomplete:
                raise ThreadInvariant("idle history has an unterminated turn")
            current = await self.thread.active()
            if current and outcome != "unknown":
                raise ThreadInvariant("idle delivery has no durable terminal")
            await self.thread.ready()
            event = current or await self.thread.claim_next()
            if not event:
                return
            # The existing delivery was checked above. A freshly claimed one
            # must also be checked, including after send acknowledgement loss.
            if not current and await self._delivery_status(client, event) != "unknown":
                raise ThreadInvariant("new delivery already exists")
            if await self.thread.abort_requested(event.id):
                await self.thread.transition(
                    event.id, "cancelled", "cancelled_before_send"
                )
                old_stream = stream
                continue
            if not event.text:
                await self.thread.transition(
                    event.id, "failed", "invalid_delivery_text"
                )
                old_stream = stream
                continue
            result = await client.call(
                "send",
                session_id=session,
                delivery_id=event.delivery_id,
                text=event.text,
            )
            if (
                result.get("accepted") is not True
                or result.get("session_id") != session
            ):
                raise ThreadInvariant("invalid send result")
            await self.thread.transition(event.id, "running")
            old_stream = stream

    @staticmethod
    async def _delivery_status(client, event):
        result = await client.call("delivery_status", delivery_id=event.delivery_id)
        status = result["status"]
        if status == "evicted":
            status = result["outcome"]
        if result["delivery_id"] != event.delivery_id or status not in (
            "unknown",
            "delivered",
        ):
            raise ThreadInvariant("unsupported delivery status")
        return status

    async def _register_pending(self, client, session):
        for request in await self.thread.pending_causes(session):
            cause = request["correlation_key"]
            try:
                result = await client.call(Z2_REGISTER, **request)
            except Rejected as exc:
                if exc.code == -32005 and exc.data == {
                    "code": "notification_context_work_retired"
                }:
                    await self.thread.cause_result(cause, "retired")
                    continue
                raise Unavailable(
                    "notification registration refused", "z2_registration"
                ) from None
            if (
                set(result)
                != {
                    "accepted",
                    "duplicate",
                    "session_id",
                    "work",
                    "correlation_key",
                    "expires_at",
                }
                or result["accepted"] is not True
                or type(result["duplicate"]) is not bool
                or any(
                    result[key] != request[key]
                    for key in ("session_id", "work", "correlation_key")
                )
                or not isinstance(result["expires_at"], str)
                or not re.fullmatch(
                    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z",
                    result["expires_at"],
                )
            ):
                raise Unavailable(
                    "invalid notification registration result", "z2_protocol"
                )
            try:
                datetime.fromisoformat(result["expires_at"])
            except ValueError:
                raise Unavailable(
                    "invalid notification expiry", "z2_protocol"
                ) from None
            await self.thread.cause_result(cause, "accepted", result["expires_at"])
        return await self.thread.has_retired_cause(session)

    @staticmethod
    async def _history(client, session, joined, cursor):
        pages, seen = [], set()
        page = joined
        validator = joined["history_validator"]
        previous = None
        while True:
            rows = page["messages"]
            if not isinstance(rows, list) or any(
                not isinstance(row["id"], str) or not row["id"] for row in rows
            ):
                raise ThreadInvariant("invalid history rows")
            ids = [row["id"] for row in rows]
            if len(ids) != len(set(ids)) or seen.intersection(ids):
                raise ThreadInvariant("duplicate history identity")
            seen.update(ids)
            if cursor in ids:
                pages.append(rows[ids.index(cursor) + 1 :])
                break
            pages.append(rows)
            before = page["next_before"]
            if before is None:
                if cursor is not None:
                    raise ThreadInvariant("history cursor missing")
                break
            if (
                type(before) is not int
                or before < 0
                or (previous is not None and before >= previous)
            ):
                raise ThreadInvariant("invalid paging cursor")
            previous = before
            page = await client.call(
                "session_history",
                session_id=session,
                before=before,
                history_validator=validator,
            )
        return [row for page in reversed(pages) for row in page]

    @staticmethod
    async def _wait_for_turn(client, session, stream, old_stream):
        seq = 0
        while True:
            frame = await client.events.get()
            if frame is None:
                raise Unavailable("subscription disconnected")
            event = frame["event"]
            if old_stream is not None and frame.get("stream_id") == old_stream:
                continue
            if event == "server_closing":
                raise Unavailable("server closing")
            if frame.get("stream_id") is None and "seq" not in frame:
                continue  # controller events ahead of the first join
            seq += 1
            if (
                frame["stream_id"] != stream
                or frame["session_id"] != session
                or type(frame.get("seq")) is not int
                or frame["seq"] != seq
            ):
                raise ThreadInvariant("invalid subscription sequence")
            if event == "approval_request":
                raise Unavailable(
                    "approval projection is deferred", "approval_unsupported"
                )
            if event == "agent_end":
                return
