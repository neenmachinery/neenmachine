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
from ._main_replay import (
    ASSOCIATED,
    approval_decisions,
    association_items,
    completed_turns,
    notification_id,
    tool_identity,
    z2_context,
    z2_work,
)
from .approvals import (
    BUILTIN_SUBJECTS,
    Approvals,
    builtin_call,
    builtin_results,
    execute,
)
from .conversations import DEFAULT_TITLE, context_label, key, message, now
from .main_thread import ThreadInvariant, host_context, tool_message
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

Z1_FEATURE = "delivery_tool_policy_v1"
Z1_POLICY = "delivery_tool_policy"
MAIN_FEATURES = (
    Z1_FEATURE,
    Z2_FEATURE,
    "notification_context_terminal_association_v1",
    "idempotent_new_session_v1",
    "session_tree_budget_v1",
    "session_tree_budget_windows_v1",
    "abort_scope",
    context.FEATURE,  # send_host_context: the channel envelope (D4)
    "session_history_fidelity",  # tool rows and cards from history (D6)
)
# Optional (ZETA-522): abort only the turn a named delivery started. Without it
# the runner keeps the proof-based abort (D3).
ABORT_EXPECTED = "abort_expected_delivery"
# An admission never waits longer than this for the resident controller.
ENQUEUE_DEADLINE = 5
WINDOW = "session_tree_budget_window"
WINDOW_CHANGED = "session_tree_budget_window_changed"
WINDOW_LIMITS = {
    "requests": 2**63 - 1,
    "tokens": 5_000_000,
    "provider_turns": 2**63 - 1,
}
WINDOW_WARNINGS = (70, 90)
# Largest live reply increment per view frame (the bound Engine uses).
DELTA_CHARS = 8000
NM_BASE_TOOLS = tuple(f"nm__{name}" for name in (NM_QUERY, NM_WRITE, NM_DESCRIBE))


def delivery_policy(authority):
    if authority not in ("interactive", "read_only"):
        raise ThreadInvariant("invalid delivery authority")
    interactive = authority == "interactive"
    tools = (
        NM_BASE_TOOLS
        if interactive
        else tuple(tool for tool in NM_BASE_TOOLS if tool != f"nm__{NM_WRITE}")
    )
    mode = "ask" if interactive else "deny"
    return {"tools": list(tools), "approval_mode": mode}, {
        "tools": "restricted",
        "tool_count": len(tools),
        "approval_mode": mode,
        "revision": 1,
    }


def require_policy(actual, authority):
    _, expected = delivery_policy(authority)
    if actual != expected or any(
        type(actual[k]) is not int for k in ("revision", "tool_count")
    ):
        raise Unavailable("delivery policy disagrees", "z1_policy_mismatch")


def _require_budget_metrics(snapshot, limits):
    used, remaining = snapshot["used"], snapshot["remaining"]
    if (
        snapshot["limits"] != limits
        or set(used) != set(limits)
        or set(remaining) != set(limits)
        or any(
            type(n) is not int or n < 0
            for m in (snapshot["limits"], used, remaining)
            for n in m.values()
        )
        or any(remaining[k] != max(0, limit - used[k]) for k, limit in limits.items())
        or any(used[k] > limits[k] for k in ("requests", "provider_turns"))
    ):
        raise ValueError
    return used


def _utc_timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)",
        value,
    ):
        raise ValueError
    return datetime.fromisoformat(value)


def _window_snapshot(value, session):
    try:
        snapshot = value[WINDOW]
        if "session_tree_budget" in value or set(snapshot) != {
            "root_session_id",
            "state",
            "kind",
            "window_id",
            "starts_at",
            "ends_at",
            "warning_percents",
            "limits",
            "used",
            "remaining",
            "exhausted",
            "in_flight",
            "updated_at",
            "next_warning_percent",
        }:
            raise ValueError
        used = _require_budget_metrics(snapshot, WINDOW_LIMITS)
        start, end, updated = (
            _utc_timestamp(snapshot[k]) for k in ("starts_at", "ends_at", "updated_at")
        )
        exhausted = [k for k, n in WINDOW_LIMITS.items() if used[k] >= n]
        percent = max(used[k] * 100 // n for k, n in WINDOW_LIMITS.items())
        next_warning = next((p for p in WINDOW_WARNINGS if p > percent), None)
        if (
            snapshot["root_session_id"] != session
            or snapshot["kind"] != "utc_day"
            or snapshot["window_id"] != start.date().isoformat()
            or start != datetime.combine(start.date(), datetime.min.time(), UTC)
            or end != start + timedelta(days=1)
            or updated < start  # Late settlements can update past the exclusive end.
            or snapshot["warning_percents"] != list(WINDOW_WARNINGS)
            or any(type(n) is not int for n in snapshot["warning_percents"])
            or type(snapshot["in_flight"]) is not int
            or not 0 <= snapshot["in_flight"] <= used["requests"]
            or snapshot["exhausted"] != exhausted
            or snapshot["state"]
            != ("exhausted" if exhausted else "warning" if percent >= 70 else "active")
            or snapshot["next_warning_percent"] != next_warning
            or type(snapshot["next_warning_percent"]) is not type(next_warning)
        ):
            raise ValueError
    except ValueError, TypeError, KeyError, AttributeError, OverflowError:
        raise Unavailable(
            "invalid tree budget snapshot", "budget_window_invalid"
        ) from None
    return snapshot


def _window_event(data, session):
    snapshot = _window_snapshot(data, session)
    try:
        transition, identity, day = (
            data[k] for k in ("transition", "event_id", "window_id")
        )
        if (
            not isinstance(identity, str)
            or not re.fullmatch(r"[0-9a-f]{64}", identity)
            or day != snapshot["window_id"]
        ):
            raise ValueError
        extra = set(data) - {"transition", "event_id", "window_id", WINDOW}
        if transition == "renewal":
            previous = data["previous_window_id"]
            delta = (
                datetime.fromisoformat(day) - datetime.fromisoformat(previous)
            ).days
            if (
                extra != {"previous_window_id", "skipped_windows"}
                or delta < 1
                or previous != datetime.fromisoformat(previous).date().isoformat()
                or type(data["skipped_windows"]) is not int
                or data["skipped_windows"] != delta - 1
                or any(snapshot["used"].values())
                or snapshot["in_flight"]
                or snapshot["updated_at"][:10] != day
            ):
                raise ValueError
            return snapshot, None
        metric, source, kind = (
            data[k] for k in ("metric", "source_session_id", "source_kind")
        )
        if (
            metric not in WINDOW_LIMITS
            or not isinstance(source, str)
            or not re.fullmatch(r"[A-Za-z0-9_:-]{1,128}", source)
            or kind
            not in ("foreground", "background", "notification", "compaction", "memory")
        ):
            raise ValueError
        fields = {"metric", "source_session_id", "source_kind"}
        if transition == "warning" and extra == fields | {"threshold_percent"}:
            percent = data["threshold_percent"]
            if (
                type(percent) is int
                and percent in WINDOW_WARNINGS
                and snapshot["used"][metric] * 100 >= WINDOW_LIMITS[metric] * percent
            ):
                return snapshot, (identity, metric, day, percent)
        if (
            transition == "exhausted"
            and extra == fields
            and metric in snapshot["exhausted"]
        ):
            return snapshot, None
    except ValueError, TypeError, KeyError:
        pass
    raise Unavailable("invalid budget window event", "budget_window_invalid")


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

    async def hello(self, mode):
        info = await self.call(
            "hello",
            protocol_version="1.2",
            features=(*FEATURES, context.FEATURE, accounts.CALLBACK),
        )
        self.check_hello(info, mode)
        self.check_mcp(await self.call("mcp_server_list", scope="effective"))
        return info["instance_id"]

    def check_hello(self, info, mode, required=FEATURES):
        caps = info.get("capabilities")
        features = caps.get("features") if isinstance(caps, dict) else None
        if (
            not isinstance(features, list)
            or not all(isinstance(f, str) for f in features)
            or not set(required) <= set(features)
            or info.get("protocol_version") != "1.2"
            or not isinstance(info.get("instance_id"), str)
            or not info["instance_id"]
        ):
            raise Unavailable(
                "engine capabilities do not match the pin", "protocol_mismatch"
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
        self.capabilities = sorted(
            set(features).intersection((*required, context.FEATURE, accounts.CALLBACK))
        )
        self.host_context = context.FEATURE in self.capabilities

    @staticmethod
    def check_mcp(listing):
        items = listing.get("data", {}).get("items", [])
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            raise Unavailable("invalid MCP listing", "mcp_unavailable")
        if not any(
            item.get("name") == "nm"
            and item.get("scope") == "user"
            and item.get("enabled") is True
            and item.get("trusted") is True
            for item in items
        ):
            raise Unavailable(
                "trusted agent MCP server is not configured", "mcp_unavailable"
            )
        return items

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

        async def settle(result):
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

        return await execute(self.tools.registry, validated, id, settle)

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


def _track_history_identities(rows, seen):
    if not isinstance(rows, list) or any(
        not isinstance(row["id"], str) or not row["id"] for row in rows
    ):
        raise ThreadInvariant("invalid history rows")
    # The exact approval-history projection uses the enclosing message
    # id for each request row; request_id disambiguates those shadows.
    identities = [
        (row["id"], row.get("request_id"))
        if row.get("event") == "approval_request"
        else (row["id"], None)
        for row in rows
    ]
    if len(identities) != len(set(identities)) or seen.intersection(identities):
        raise ThreadInvariant("duplicate history identity")
    seen.update(identities)


def _require_replay_frame(frame, session, stream, seq):
    if (
        frame["stream_id"] != stream
        or frame["session_id"] != session
        or type(frame.get("seq")) is not int
        or frame["seq"] != seq
    ):
        raise ThreadInvariant("invalid subscription sequence")


def _replay_status(joined, old_stream):
    replay = joined["replay"]
    stream = replay["stream_id"]
    if (
        not isinstance(stream, str)
        or not stream
        or stream == old_stream
        or replay["history_seq"] != 0
    ):
        raise ThreadInvariant("invalid replay baseline")
    status = joined["status"]
    if (
        status["state"] not in ("idle", "running", "tool")
        or not isinstance(status["pending_approvals"], list)
        or status["pending_approvals_truncated"] is not False
    ):
        raise ThreadInvariant("unsupported session status")
    return stream, status["state"] == "idle", status["pending_approvals"]


def _require_turn_policy(rows, authority):
    policies = [
        row["data"]
        for row in rows
        if row.get("event") == "delivery_tool_policy_changed"
    ]
    require_policy(policies[0] if len(policies) == 1 else None, authority)


def _prove_replay_policy(active, completed, segment, owner, idle):
    """Verify committed deliveries and return the proven foreground segment, if any."""
    if active is None:
        return None
    for turn, turn_rows in completed:
        if turn.delivery_id == active.delivery_id:
            _require_turn_policy(turn_rows, active.authority)
    if idle or owner.delivery_id != active.delivery_id:
        return None
    _require_turn_policy(segment, active.authority)
    return segment


def _direct_approval(frame):
    return (
        frame.get("delegated") is False
        and "agent_instance_id" not in frame
        and "harness" not in frame
    )


class PublicationFailed(RuntimeError):
    """A local view could not be published; its durable source is unchanged."""


class MainThreadRunner:
    """One dormant resident controller for the main thread.

    run(stop) holds one attached controller: it reconciles, drains the FIFO,
    and then waits for a local wake (enqueue, stop request, cause) or a server
    frame, until a block or until `stop` is set at an idle point. Cancel the
    task to stop at once. No timer retries a blocked controller; the future
    composition owns reconnect backoff.

    The optional local publisher receives (conversation_id, kind, data). It
    must apply a repeated (kind, data["id"]) as an upsert, not a new effect.
    A fresh runner republishes committed messages and the latest status, not
    outbound deliveries. A failed publication interrupts this wake.
    """

    def __init__(self, thread, path, *, tools=None, revision=None, publish=None):
        self.thread = thread
        self.path = path
        self._client = None
        self.tools = tools
        self.approvals = Approvals(None, revision)
        self._approval_lock = asyncio.Lock()
        self._published_approvals = set()
        self._foreground = None
        self._pending = set()
        self._confirmed = {}
        self._published_warnings = set()
        self._live_associations = {}
        self.lock = asyncio.Lock()
        self._publish = publish
        self._published_message = 0
        self._published_status = None
        # Set by every local input; the attached controller handles it.
        self.wake = asyncio.Event()
        self.attached = asyncio.Event()
        self._getter = None
        self._abort_proof = None
        self._aborts_sent = set()
        self._conditional_abort = False

    async def register_cause(self, event_id, *, work, context, ttl_seconds=None):
        """Stage an immutable local registration for the next controller wake."""
        session = (await self.thread.checkpoint())["session_id"]
        if not session:
            raise Unavailable("no durable session", "main_session_unbound")
        kind, identity = z2_work(session, work)
        if ttl_seconds is not None and (
            type(ttl_seconds) is not int or not 60 <= ttl_seconds <= 2592000
        ):
            raise ValueError("invalid ttl")
        request = await self.thread.stage_cause(
            event_id, session, kind, identity, z2_context(context), ttl_seconds
        )
        self.wake.set()
        return request["correlation_key"]

    async def cancel(self, event_id, *, channel, external_thread=None, expect):
        """Stop an event within the requester's scope (MainThread.cancel)."""
        result = await self.thread.cancel(
            event_id, channel=channel, external_thread=external_thread, expect=expect
        )
        self.wake.set()
        return result

    async def run(self, stop):
        async with self.lock:
            client = None
            try:
                await self._publish_committed()
                client = await Client.connect(self.path)
                await self._negotiate(client)
                self._live_associations.clear()
                await self._run_bound(client, stop)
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
                self._client = None
                self.attached.clear()
                if self._getter:
                    self._getter.cancel()
                    self._getter = None
                self._abort_proof = None
                self._aborts_sent.clear()
                self._conditional_abort = False
                self._clear_foreground()
                if self.tools:
                    self.tools.end_main()
                if client:
                    await client.close()
            await self._publish_committed()

    async def _publish_committed(self):
        if self._publish is None:
            return
        while True:
            messages, status = await self.thread.publication_batch(
                self._published_message
            )
            if not messages:
                break
            for value in messages:
                seq = value.pop("seq")
                await self._publish_view("message", value)
                self._published_message = seq
        await self._publish_approval_journal()
        for warning in await self.thread.warnings():
            if warning["id"] not in self._published_warnings:
                await self._publish_view("usage_warning", warning)
                self._published_warnings.add(warning["id"])
        if status and status["id"] != self._published_status:
            identity = status["id"]
            await self._publish_view("runner_status", status)
            self._published_status = identity

    async def _publish_approval_journal(self):
        for kind, value, version in await self.thread._db(self._approval_views):
            if version not in self._published_approvals:
                await self._publish_view(kind, value)
                self._published_approvals.add(version)

    def _approval_views(self, db):
        result = []
        for row in self.approvals.generalized(db, self.thread.conversation_id):
            result.append(
                ("approval", json.loads(row["view"]), (row["id"], row["state"]))
            )
        for row in db.execute(
            "SELECT * FROM audit_events WHERE conversation_id=? ORDER BY rowid",
            (self.thread.conversation_id,),
        ):
            result.append(("audit", dict(row), (row["id"],)))
        return result

    def _clear_foreground(self):
        self._foreground = None
        self._pending.clear()
        self._confirmed.clear()
        if self.tools and self.tools.main_scope is not None:
            self.tools.permit_write(())

    def _settle_approval(self, db, row, state, still_pending, results):
        if state:
            if state == "approved" and row["intent"] != "approve":
                raise ThreadInvariant("approval without local intent")
            self.approvals.resolve(db, row["id"], state)
        if row["tool"] in BUILTIN_SUBJECTS:
            # Zeta runs an approved built-in; its history result is the end.
            self.approvals.builtin_ended(
                db, row["id"], results.get(row["request"]), still_pending
            )
        elif not still_pending:
            if row["state"] == "pending" and not state:
                self.approvals.resolve(db, row["id"], "expired")
            self.approvals.tool_ended(db, row["id"])

    async def _settle_orphans(self, session, active, ends, pending, idle, results):
        def reconcile(db):
            for row in self.approvals.generalized(db, self.thread.conversation_id):
                if row["session"] != session:
                    continue
                still_pending = row["request"] in pending or (
                    not idle and active and active.id == row["event_id"]
                )
                self._settle_approval(
                    db,
                    row,
                    ends.get((row["delivery"], row["request"])),
                    still_pending,
                    results,
                )

        await self.thread._db(reconcile, write=True)

    def _validate_proposal(self, frame, proven_call, known, delivery, live):
        call = frame.get("tool_call")
        if (
            not self.tools
            or not _direct_approval(frame)
            or not isinstance(call, dict)
            or call != proven_call
            or not isinstance(call.get("id"), str)
            or not 0 < len(call["id"]) <= 256
        ):
            raise ValueError
        call_id = key(delivery, "tool", call["id"])
        if call.get("name") in BUILTIN_SUBJECTS:
            validated = builtin_call(call)
        elif call.get("name") == f"nm__{NM_WRITE}":
            action, params = selection(NM_WRITE, call.get("arguments"))
            validated = self.tools.registry.prepare_write(action, params)
            if validated.preview.get("reversible") is not True:
                raise ValueError
        else:
            raise ValueError
        if known and (
            known["digest"] != validated.digest
            or known["state"] != "pending"
            or json.loads(known["view"])["call_id"] != call_id
        ):
            raise ValueError
        if not live and not (known and known["intent"]):
            raise ValueError
        return validated, call_id

    async def _propose_pending(self, client, session, owner, frames, live, proposals):
        self._pending.clear()
        for frame in frames:
            await self._reconcile_proposal(
                client, session, owner, frame, live, proposals
            )

    async def _reconcile_proposal(self, client, session, owner, frame, live, proposals):
        request = frame.get("request_id")
        valid_request = isinstance(request, str) and 0 < len(request) <= 256
        delivery = owner.delivery_id if owner else "unowned"
        id = key(
            session, delivery, "approval", request if valid_request else "malformed"
        )
        known = await self.thread._db(
            lambda db: db.execute(
                "SELECT a.* FROM approvals a JOIN approval_presenters p USING(id) WHERE a.id=?",
                (id,),
            ).fetchone()
        )
        try:
            if not valid_request or owner is None:
                raise ValueError
            validated, call_id = self._validate_proposal(
                frame, proposals.get(request), known, delivery, live
            )
        except ValueError:
            call = frame.get("tool_call")
            tool = call.get("name") if isinstance(call, dict) else None
            named = isinstance(tool, str) and tool != f"nm__{NM_WRITE}"
            await self.thread._db(
                lambda db: (
                    self.approvals.denied_tool(
                        db,
                        self.thread.conversation_id,
                        session,
                        delivery,
                        id,
                        tool[:128],
                    )
                    if named
                    else self.approvals.denied_proposal(
                        db, self.thread.conversation_id, session, delivery, id
                    )
                ),
                write=True,
            )
            if not valid_request:
                raise ThreadInvariant("invalid approval request identity") from None
            if not frame.get("resolution_pending"):
                await self._forward_decision(client, id, request, "deny")
            return
        if frame.get("resolution_pending"):
            # Do not resend while the original decision is committing.
            return
        if known and known["intent"]:
            await self._forward_decision(client, id, request, known["intent"])
            return
        await self._stage_proposal(session, owner, request, id, validated, call_id)

    async def _stage_proposal(self, session, owner, request, id, validated, call_id):
        view = {
            "id": id,
            "conversation_id": self.thread.conversation_id,
            "call_id": call_id,
            "tool": validated.name,
            "state": "pending",
            "created_at": now(),
            "decided_at": None,
        } | validated.preview
        await self.thread._db(
            lambda db: (
                self.approvals.builtin_proposal(
                    db,
                    view,
                    session,
                    request,
                    owner.delivery_id,
                    validated.digest,
                    event_id=owner.id,
                )
                if validated.name in BUILTIN_SUBJECTS
                else self.approvals.proposal(
                    db,
                    view,
                    session,
                    request,
                    owner.delivery_id,
                    validated.digest,
                    validated.read_after,
                    event_id=owner.id,
                )
            ),
            write=True,
        )
        self._pending.add(id)

    async def _forward_decision(self, client, id, request, decision):
        result = await client.call(decision, request_id=request, scope="once")
        if (
            result.get("accepted") is not True
            or result.get("request_id") != request
            or result.get("decision") != decision
        ):
            raise Unavailable("invalid decision reply")
        view, _ = await self.thread._db(
            lambda db: self.approvals.resolve(db, id, DECISION_STATE[decision]),
            write=True,
        )
        return view

    async def decide_web(self, id, decision, actor):
        """Trusted web adapter only: actor comes from authenticated Serve identity."""
        if not isinstance(actor, str) or not re.fullmatch(r"[a-f0-9]{64}", actor):
            raise Problem(
                403, "authentication_required", "Approval requires a web identity."
            )
        async with self._approval_lock:
            client = self._client
            scope = self._foreground
            if (
                decision not in DECISION_STATE
                or not client
                or not scope
                or id not in self._pending
                or not self.tools.leased(scope)
            ):
                raise Problem(
                    409, "not_pending", "Approval is not available for a decision."
                )
            try:

                def intend(db):
                    request, _ = self.approvals.intent(
                        db, id, scope[0], scope[1], decision, actor
                    )
                    tool = db.execute(
                        "SELECT tool FROM approvals WHERE id=?", (id,)
                    ).fetchone()
                    return request, tool and tool["tool"]

                request, tool = await self.thread._db(intend, write=True)
                if not request:
                    raise Problem(
                        409, "not_pending", "Approval is not available for a decision."
                    )
                confirmed = asyncio.Event()
                # Only an nm_write card waits for _mutate; zeta runs a built-in.
                if decision == "approve" and tool not in BUILTIN_SUBJECTS:
                    self._confirmed[id] = confirmed
                view = await self._forward_decision(client, id, request, decision)
                confirmed.set()
                self._pending.discard(id)
                return view
            except (
                asyncio.CancelledError,
                Unavailable,
                Rejected,
                DatabaseBusy,
                sqlite3.Error,
            ):
                self._clear_foreground()
                client.writer.close()
                raise

    async def _mutate(self, validated, headers):
        scope = self._foreground
        if (
            not scope
            or not self._client
            or self._client.reader.done()
            or not self.tools.valid(headers)
            or not self.tools.leased(scope)
        ):
            return {"error": "approval_required"}
        if len(self._confirmed) != 1:
            return {"error": "approval_required"}
        id, confirmed = next(iter(self._confirmed.items()))
        try:
            await asyncio.wait_for(confirmed.wait(), 2)
        except TimeoutError:
            return {"error": "approval_required"}
        if not self.tools.valid(headers) or not self.tools.leased(scope):
            return {"error": "approval_required"}
        claimed, _ = await self.thread._db(
            lambda db: self.approvals.claim(
                db,
                self.thread.conversation_id,
                validated.name,
                validated.digest,
                scope=id,
            ),
            write=True,
        )
        if not claimed:
            unknown = await self.approvals.unknown(
                self.thread.conversation_id, validated.name, validated.digest
            )
            return (
                {"error": "outcome_unknown", "read_after": validated.read_after}
                if unknown
                else {"error": "approval_required"}
            )
        self._confirmed.pop(id, None)
        if not self.tools.valid(headers) or not self.tools.leased(scope):
            await self.thread._db(
                lambda db: self.approvals.result(db, id, "not_run"), write=True
            )
            return {"error": "approval_required"}
        return await execute(
            self.tools.registry,
            validated,
            id,
            lambda result: self.thread._db(
                lambda db: self.approvals.result(db, id, result), write=True
            ),
        )

    async def _publish_view(self, kind, value):
        try:
            await self._publish(self.thread.conversation_id, kind, value)
        except Exception:  # noqa: BLE001 - isolate exceptions from the injected sink
            # A local sink failure is not a wire or reconciliation failure.
            raise PublicationFailed("main-thread publication failed") from None

    async def _negotiate(self, client):
        required = (*FEATURES, *MAIN_FEATURES)
        info = await client.call(
            "hello", protocol_version="1.2", features=(*required, ABORT_EXPECTED)
        )
        client.check_hello(info, "ask", required)
        self._conditional_abort = ABORT_EXPECTED in info["capabilities"]["features"]
        methods = info["capabilities"].get("requests")
        if (
            not isinstance(methods, list)
            or not all(isinstance(m, str) for m in methods)
            or Z2_REGISTER not in methods
        ):
            raise Unavailable("missing registration contract", "protocol_mismatch")
        items = client.check_mcp(
            await client.call("mcp_server_list", scope="effective")
        )
        if [item.get("name") for item in items if item.get("enabled") is True] != [
            "nm"
        ]:
            raise Unavailable("unexpected enabled MCP server", "policy_mismatch")

    async def _run_bound(self, client, stop):
        session = await self._create_or_resume(client, attach_tools=True)
        self._client = client
        self.attached.set()
        await self._on_local_wake(client, session)
        stream = None
        while True:
            self._discard_previous_frames(client)
            active, outcome = await self._reconcile_delivery(client)
            old_stream = stream
            stream, idle = await self._replay(client, session, old_stream)
            if not idle:
                await self._wait_for_turn(client, session, stream, old_stream, active)
                continue
            if await self._dispatch_next(client, session, outcome):
                continue
            if stop.is_set() or await self._wait_while_idle(
                client, session, stream, old_stream, stop
            ):
                return

    async def _on_local_wake(self, client, session):
        self.wake.clear()
        await self._register_pending(client, session)

    async def _create_or_resume(self, client, *, attach_tools):
        checkpoint = await self.thread.checkpoint()
        session = checkpoint["session_id"]
        params = {
            "session_tree_budget": dict(
                zip(
                    ("request_limit", "token_limit", "provider_turn_limit"),
                    WINDOW_LIMITS.values(),
                    strict=True,
                )
            ),
            WINDOW: {"kind": "utc_day", "warning_percents": list(WINDOW_WARNINGS)},
        }
        if attach_tools and self.tools:
            params["mcp_bindings"] = self.tools.begin_main(
                self.thread.conversation_id, self._mutate
            )
        operation = checkpoint["operation_id"]
        try:
            if session:
                result = await client.call("resume", session_id=session, **params)
            else:
                if (
                    not isinstance(operation, str)
                    or not 1 <= len(operation.encode()) <= 128
                ):
                    raise ThreadInvariant("invalid root operation identity")
                result = await client.call(
                    "new_session", operation_id=operation, **params
                )
        except Rejected as exc:
            code = exc.safe_code
            if session and (exc.code, code) == (
                -32005,
                "session_tree_budget_window_conflict",
            ):
                raise Unavailable("immutable budget disagrees", code) from None
            if not session and (exc.code, code) in {
                (-32005, "new_session_operation_conflict"),
                (-32005, "new_session_operation_collision"),
                (-32602, "new_session_operation_settings_too_large"),
            }:
                raise Unavailable("root creation refused", code) from None
            if (
                not session
                and (exc.code, code) == (-32004, "new_session_operation_in_progress")
                and exc.data.get("retryable") is True
            ):
                raise Unavailable("root creation must retry", code) from None
            raise
        identity = result.get("session", {}).get("session_id")
        if (
            not isinstance(identity, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", identity)
            or (session and session != identity)
            or (not session and type(result.get("duplicate")) is not bool)
            or ("attached" in result and result["attached"] != "live_turn")
        ):
            raise Unavailable("invalid root attachment", "root_attachment_invalid")
        snapshot = _window_snapshot(result, identity)
        if not session:
            await self.thread.bind_session(operation, identity)
        await self.thread.observe_window(snapshot)
        return identity

    async def enqueue(self, event):
        """Admit with fresh status from the bound root, sharing its controller.

        Never waits longer than ENQUEUE_DEADLINE for the controller: on a
        deadline or a lost connection nothing is admitted and Unavailable
        names `engine_unavailable`, which a caller may retry.
        """

        async def observe(session):
            try:
                return await asyncio.wait_for(fresh(session), ENQUEUE_DEADLINE)
            except TimeoutError:
                raise Unavailable("engine unavailable", "engine_unavailable") from None
            except Unavailable as exc:
                if exc.cause in ("stream_interrupted", "socket_unavailable"):
                    raise Unavailable(
                        "engine unavailable", "engine_unavailable"
                    ) from None
                raise

        async def fresh(session):
            if self._client is None and self.lock.locked():
                # A wake is connecting; use its controller once it attaches.
                await self.attached.wait()
            if (client := self._client) is not None:
                return await self._status_window(client, session)
            # Losing this lock to a new wake ends in the deadline, never a wait
            # for a whole run.
            async with self.lock:
                client = await Client.connect(self.path)
                try:
                    await self._negotiate(client)
                    if (
                        await self._create_or_resume(client, attach_tools=False)
                        != session
                    ):
                        raise ThreadInvariant("admission session changed")
                    return await self._status_window(client, session)
                finally:
                    await client.close()

        receipt = await self.thread.enqueue(event, observe=observe)
        if receipt.state == "accepted":
            self.wake.set()
        return receipt

    @staticmethod
    async def _status_window(client, session):
        return _window_snapshot(
            await client.call("status", session_id=session), session
        )

    def _discard_previous_frames(self, client):
        # The next authoritative snapshot replaces these frames, including any
        # committed terminal. Disconnects and unsupported approvals still block.
        if self._getter is not None and self._getter.done():
            getter, self._getter = self._getter, None
            MainThreadRunner._check_frame(getter.result())
        while not client.events.empty():
            MainThreadRunner._check_frame(client.events.get_nowait())

    @staticmethod
    def _check_frame(frame):
        if frame is None or frame.get("event") == "server_closing":
            raise Unavailable("subscription disconnected")

    async def _reconcile_delivery(self, client):
        active = await self.thread.active()
        if active is None:
            return None, None
        outcome = await self._delivery_status(client, active)
        if outcome == "delivered" and active.state == "dispatching":
            await self.thread.transition(active.id, "running")
            active = await self.thread.active()  # running: the send was acked
        if outcome == "unknown" and active.state == "running":
            raise ThreadInvariant("confirmed delivery disappeared")
        return active, outcome

    async def _replay(self, client, session, old_stream):
        try:
            joined = await client.call(
                "session_history_and_subscribe", session_id=session
            )
            stream, idle, frames = _replay_status(joined, old_stream)
            rows = await self._history(client, session, joined)
        except Rejected as exc:
            if exc.code == -32005 and exc.data == {
                "code": "state_unavailable",
                "retryable": True,
            }:
                raise Unavailable(
                    "active history unavailable", "history_state_unavailable"
                ) from None
            raise
        cursor = (await self.thread.checkpoint())["cursor"]
        active = await self.thread.active()
        completed, next_cursor, segment, owner = completed_turns(
            session,
            rows,
            cursor,
            self._live_associations,
            active and active.delivery_id,
            idle,
        )
        await self.thread.budget_events(
            [
                _window_event(row["data"], session)
                for row in rows
                if row.get("event") == WINDOW_CHANGED
            ]
        )
        foreground = _prove_replay_policy(active, completed, segment, owner, idle)
        self._track_foreground(None, active, replay=foreground is not None)
        await self._reconcile_approvals(
            client, session, active, rows, frames, idle, foreground
        )
        await self.thread.project(
            session, cursor, [turn for turn, _ in completed], next_cursor
        )
        await self._publish_committed()
        return stream, idle

    async def _reconcile_approvals(
        self, client, session, active, rows, frames, idle, foreground
    ):
        owner = active if foreground is not None else None
        live = bool(
            owner
            and self.tools
            and self._foreground == (session, owner.delivery_id, owner.id)
            and self.tools.leased(self._foreground)
        )
        if not live:
            self._clear_foreground()
        pending = {
            f["request_id"] for f in frames if isinstance(f.get("request_id"), str)
        }
        proposals = {
            row["request_id"]: row.get("tool_call")
            for row in foreground or ()
            if row.get("event") == "approval_request"
            and isinstance(row.get("request_id"), str)
            and _direct_approval(row)
        }
        async with self._approval_lock:
            await self._settle_orphans(
                session,
                active,
                approval_decisions(rows, active and active.delivery_id, idle),
                pending,
                idle,
                builtin_results(rows),
            )
            await self._propose_pending(client, session, owner, frames, live, proposals)

    async def _dispatch_next(self, client, session, outcome):
        snapshot = await self._status_window(client, session)
        reason = await self.thread.observe_window(snapshot)
        if reason:
            raise Unavailable("tree budget does not admit a new delivery", reason)
        current = await self.thread.active()
        if current and outcome != "unknown":
            raise ThreadInvariant("idle delivery has no durable terminal")
        event = current or await self.thread.claim_next()
        if event is None:
            await self.thread.ready()
            return False
        # A new claim must be checked just like an existing dispatching event.
        if not current and await self._delivery_status(client, event) != "unknown":
            raise ThreadInvariant("new delivery already exists")
        if await self.thread.abort_requested(event.id):
            await self.thread.transition(event.id, "cancelled", "cancelled_before_send")
        elif not event.text:
            await self.thread.transition(event.id, "failed", "invalid_delivery_text")
        else:
            try:
                envelope = host_context(event)
            except context.ContextError as exc:
                # Refused before send: zeta would reject it and deliver nothing.
                await self.thread.transition(event.id, "failed", exc.code)
            else:
                await self._send(client, session, event, envelope)
        await self.thread.ready()
        await self._publish_committed()
        return True

    async def _send(self, client, session, event, envelope):
        policy, _ = delivery_policy(event.authority)
        result = await client.call(
            "send",
            session_id=session,
            delivery_id=event.delivery_id,
            text=event.text,
            delivery_tool_policy=policy,
            host_context=envelope,
        )
        require_policy(result.get(Z1_POLICY), event.authority)
        if result.get("accepted") is not True or result.get("session_id") != session:
            raise ThreadInvariant("invalid send result")
        await self.thread.transition(event.id, "running")
        if self.tools and event.authority == "interactive":
            self._foreground = (session, event.delivery_id, event.id)
            self.tools.permit_write(self._foreground)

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
            try:
                status = result["status"]
                fields = {
                    "accepted",
                    "duplicate",
                    "session_id",
                    "work",
                    "correlation_key",
                    "expires_at",
                    "status",
                }
                source = None
                if status == "terminal_associated":
                    fields.add("source")
                    source = notification_id(result["source"])
                if (
                    status not in ("registered", "terminal_associated")
                    or set(result) != fields
                    or result["accepted"] is not True
                    or type(result["duplicate"]) is not bool
                    or any(
                        result[k] != request[k]
                        for k in ("session_id", "work", "correlation_key")
                    )
                ):
                    raise ValueError
                _utc_timestamp(result["expires_at"])
            except KeyError, TypeError, ValueError:
                raise Unavailable(
                    "invalid notification registration result", "z2_registration"
                ) from None
            await self.thread.cause_result(
                cause, "accepted", result["expires_at"], source
            )

    @staticmethod
    async def _history(client, session, joined):
        pages, seen = [], set()
        page = joined
        validator = joined["history_validator"]
        previous = None
        while True:
            rows = page["messages"]
            _track_history_identities(rows, seen)
            pages.append(rows)
            before = page["next_before"]
            if before is None:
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

    async def _observe_live(self, session, frame):
        if frame["event"] == ASSOCIATED:
            for source, proof in association_items(session, frame.get("data")).items():
                key = (session, source)
                if self._live_associations.setdefault(key, proof) != proof:
                    self._live_associations[key] = None
        if frame["event"] == WINDOW_CHANGED:
            # Publish crossings in durable history order, including missing live frames.
            _window_event(frame["data"], session)
        if (
            frame["event"] == "error"
            and frame.get("error", {}).get("code") == "session_tree_budget_exhausted"
        ):
            snapshot = _window_snapshot(frame.get("data"), session)
            if snapshot["state"] != "exhausted":
                raise Unavailable("invalid budget refusal", "budget_window_invalid")
            await self.thread.observe_window(snapshot)
            raise Unavailable("tree budget refused work", "tree_budget_exhausted")

    async def _next_frame(self, client, stop=None):
        """The next server frame, or None after a local wake or `stop`.

        One get() task survives a wake, so no frame is lost; when a frame and a
        wake arrive together, the frame comes first and the wake stays set.
        """
        if self._getter is None:
            self._getter = asyncio.ensure_future(client.events.get())
        waiters = [asyncio.ensure_future(self.wake.wait())]
        if stop is not None:
            waiters.append(asyncio.ensure_future(stop.wait()))
        try:
            await asyncio.wait(
                (self._getter, *waiters), return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for waiter in waiters:
                waiter.cancel()
        if not self._getter.done():
            return None
        getter, self._getter = self._getter, None
        frame = getter.result()
        MainThreadRunner._check_frame(frame)  # None is a disconnect, not a wake.
        return frame

    async def _next_live(self, client, session, stream, old_stream, seq, stop=None):
        """This stream's frame after `seq`, or None after a local wake or `stop`."""
        while True:
            frame = await self._next_frame(client, stop)
            if frame is None:
                return None
            if old_stream is not None and frame.get("stream_id") == old_stream:
                continue
            if frame["event"] == "replay_stream_ended":
                raise Unavailable("subscription ended")
            if frame.get("stream_id") is None and "seq" not in frame:
                continue  # controller events ahead of the first join
            _require_replay_frame(frame, session, stream, seq + 1)
            await self._observe_live(session, frame)
            return frame

    async def _wait_while_idle(self, client, session, stream, old_stream, stop):
        """Wait idle and attached. True when `stop` ends the run."""
        frame = await self._next_live(client, session, stream, old_stream, 0, stop)
        if frame is None:
            if stop.is_set():
                return True
            await self._on_local_wake(client, session)
        # Any frame of this stream can start a turn: replay it.
        return False

    def _track_foreground(self, frame, active, *, replay=False):
        """The one live-frame foreground tracker for a proven abort (D3).

        Called with frame=None at each join: `replay` is True when the replay
        owner proved the open tail is the active delivery. Live proof is the
        active delivery's user_message echo, then a turn_start with a null
        cause. A terminal or a wake turn_start ends either proof. Returns True
        when this frame proves the target.
        """
        if frame is None:
            self._abort_proof = "proven" if replay else None
            return replay
        event = frame["event"]
        if active is None:
            self._abort_proof = None
        elif event == "user_message" and frame.get("delivery_id") == active.delivery_id:
            self._abort_proof = self._abort_proof or "echo"
        elif event == "turn_start":
            data = frame.get("data")
            if not isinstance(data, dict) or data.get("cause") is not None:
                self._abort_proof = None
            elif self._abort_proof == "echo":
                self._abort_proof = "proven"
                return True
        elif event in ("agent_end", "error", "turn_aborted"):
            self._abort_proof = None
        return False

    async def _abort_if_proven(self, client, active):
        """Send one foreground abort per attachment for a requested stop.

        With ABORT_EXPECTED negotiated, the abort names the active delivery
        after its send ack (state running): zeta checks ownership and cancels
        in one step, so it never cancels another turn. A `skipped` reply means
        the delivery's turn is not running; replay decides its terminal, and
        nothing is retried.

        Without it (the pin), only a proven target is aborted (D3). Residual
        race: the turn can end and a notification turn start between the proof
        and zeta handling `abort`; foreground scope then cancels that
        notification turn, and zeta schedules one follow-up for it. Children,
        tasks, and the reply route are unchanged. Session scope is never used.
        """
        if (
            active is None
            or not (
                active.state == "running"
                if self._conditional_abort
                else self._abort_proof == "proven"
            )
            or active.id in self._aborts_sent
            or not await self.thread.abort_requested(active.id)
        ):
            return
        self._aborts_sent.add(active.id)
        condition = (
            {"expected_delivery_id": active.delivery_id}
            if self._conditional_abort
            else {}
        )
        result = await client.call("abort", scope="foreground", **condition)
        aborted = result.get("aborted")
        if type(aborted) is not bool or (
            "skipped" in result
            and (aborted or result["skipped"] not in ("no_turn", "other_turn"))
        ):
            raise Unavailable("invalid abort reply")

    def _frame_queued(self, client):
        return (
            self._getter is not None and self._getter.done()
        ) or not client.events.empty()

    async def _publish_live(self, session, stream, frame):
        """Ephemeral views of a running turn (D6); history decides the rows."""
        live = {
            "assistant_delta": self._live_delta,
            "tool_start": self._live_tool,
            "tool_end": self._live_tool,
        }.get(frame["event"])
        if self._publish is not None and live is not None:
            await live(session, stream, frame)

    async def _live_delta(self, session, stream, frame):
        """Publish each reply increment, as Engine does, never a running total.

        A delta carries no message id, so the committed reply's id (its
        history row) is unknown while streaming: the view is keyed to the
        stream. Binding for S4A-2: a committed reply or the turn end clears
        that stream's partial.
        """
        delta = frame.get("delta")
        if frame.get("kind") != "assistant" or not isinstance(delta, str):
            return
        identity = key("main-delta", session, stream)
        for start in range(0, len(delta), DELTA_CHARS):
            increment = delta[start : start + DELTA_CHARS]
            await self._publish_view(
                "delta", {"message_key": identity, "text": increment}
            )

    async def _live_tool(self, session, _stream, frame):
        # History holds only top-level tool_use: no committed row would ever
        # replace a nested code-mode call's or a child's card.
        if (
            frame.get("code_parent_id") is not None
            or frame.get("agent_instance_id") is not None
        ):
            return
        try:
            call_id, name = tool_identity(frame)
        except ThreadInvariant:
            return  # history decides; a live view is only a hint
        result = frame.get("tool_result")
        status = (
            "running"
            if frame["event"] == "tool_start"
            else "error"
            if not isinstance(result, dict) or result.get("is_error") is not False
            else "done"
        )
        await self._publish_view("tool", tool_message(session, call_id, name, status))

    async def _wait_for_turn(self, client, session, stream, old_stream, active):
        seq = 0
        # Frames that arrived after the join go through the tracker before
        # the first abort, so a queued terminal ends the proof first.
        drained = False
        while True:
            if not drained and not self._frame_queued(client):
                drained = True
                await self._abort_if_proven(client, active)
            frame = await self._next_live(client, session, stream, old_stream, seq)
            if frame is None:
                await self._on_local_wake(client, session)
                if drained:
                    await self._abort_if_proven(client, active)
                continue
            seq += 1
            event = frame["event"]
            proven = self._track_foreground(frame, active)
            await self._publish_live(session, stream, frame)
            if event == WINDOW_CHANGED:
                return  # Publish from ordered durable history, even mid-turn.
            if event in ("agent_end", "error", "turn_aborted"):
                self._clear_foreground()
                return
            if event in (
                "approval_request",
                "approval_end",
                "delivery_tool_policy_changed",
            ):
                return
            if proven and drained:
                await self._abort_if_proven(client, active)
