"""Fault injection against a dormant runner and a private Unix-socket peer."""

import asyncio
import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from functools import partial
from threading import Event
from uuid import uuid4

import pytest
from nm_core.agent import FEATURES, MAIN_FEATURES
from nm_core.db import connect
from nm_svc_agent import main_thread, zeta_client
from nm_svc_agent.context import ContextError
from nm_svc_agent.conversations import key
from nm_svc_agent.main_thread import MainThread, Presentation
from nm_svc_agent.steps import MAX_STEP_ROWS, reasoning_id
from nm_svc_agent.zeta_client import (
    DELTA_CHARS,
    Client,
    MainThreadRunner,
    PublicationFailed,
    Unavailable,
)

# zeta b359b8892 protocol.py:301 (ZETA-522); a literal so base runs reach it.
ABORT_EXPECTED = "abort_expected_delivery"
from test_native_agent_main_thread import (
    TEST_BUDGET,
    TEST_WINDOW,
    budget_snapshot,
    inbound,
    rows,
    stub_admission,
)


def runner_for(main, path, **kwargs):
    return MainThreadRunner(main, path, **kwargs)


def within(awaitable):
    """Bound one awaited call in a test."""
    return asyncio.wait_for(awaitable, 10)


def until_idle():
    """A stop that is already set: the runner returns at its next idle point."""
    stop = asyncio.Event()
    stop.set()
    return stop


def delivery_rows(turn, delivery):
    """One accepted delivery as zeta writes it: its input row."""
    return [{"id": turn, "role": "user", "delivery_id": delivery, "content": []}]


class MainPeer:
    """A private JSON-RPC peer. Durable effects survive connection replacement."""

    def __init__(self):
        self.mcp_servers = [
            {"name": "nm", "scope": "user", "enabled": True, "trusted": True}
        ]
        self.history = []
        self.sends = []
        self.send_params = []
        self.enforce = False
        self.approval_mode = "ask"  # a session admitted before approvals were removed
        self.calls = []
        self.delivered = set()
        self.registrations = {}
        self.version = "1.2"
        self.extra_features = [
            f for f in MAIN_FEATURES if f != "notification_context_v1"
        ]
        self.operations = {}
        self.create_duplicates = []
        self.day = "2026-01-01"
        self.terminal_source = None
        self.tokens = 0
        self.z2_requests = ["notification_context_register"]
        self.z2_features = ["notification_context_v1"]
        self.streams = 0
        self.fault = None
        self.fault_hit = asyncio.Event()
        self.release = asyncio.Event()
        self.retired = False
        self.on_register = None
        self.on_send = None
        self.clients = 0
        self.closed = asyncio.Event()
        self.closed.set()
        self.hold_turn = False
        self.running_turn = False
        self.writer = None
        self.envelopes = []
        # Optional features this server supports; hello echoes the requested ones.
        self.optional = []
        self.negotiated = []

    @staticmethod
    async def write(writer, frame):
        writer.write(json.dumps(frame).encode() + b"\n")
        await writer.drain()

    async def handle(self, reader, writer):
        self.writer = writer
        self.clients += 1
        self.closed.clear()
        try:
            while line := await reader.readline():
                frame = json.loads(line)
                method, params = frame["method"], frame["params"]
                self.calls.append((method, params))
                fault = self.fault if self.fault and self.fault[0] == method else None
                if fault:
                    self.fault = None
                    if fault[1] in ("before", "suspend"):
                        self.fault_hit.set()
                        if fault[1] == "suspend":
                            await asyncio.wait_for(self.release.wait(), 5)
                        return
                result = self.apply(method, params)
                if fault:
                    self.fault_hit.set()
                    return
                await self.write(
                    writer, {"jsonrpc": "2.0", "id": frame["id"], **result}
                )
                if method == "session_history_and_subscribe" and self.hold_turn:
                    self.hold_turn = False
                    await self.write(
                        writer,
                        {
                            "jsonrpc": "2.0",
                            "method": "event",
                            "params": {
                                "event": "agent_end",
                                "seq": 1,
                                "stream_id": f"stream-{self.streams}",
                                "session_id": "root",
                            },
                        },
                    )
        finally:
            writer.close()
            self.clients -= 1
            if not self.clients:
                self.closed.set()
            await writer.wait_closed()

    async def live_terminal(self, event="agent_end"):
        await self.write(
            self.writer,
            {
                "jsonrpc": "2.0",
                "method": "event",
                "params": {
                    "event": event,
                    "seq": 1,
                    "session_id": "root",
                    "stream_id": f"stream-{self.streams}",
                },
            },
        )

    def apply(self, method, params):
        match method:
            case "model_catalog":
                result = {
                    "models": ["gpt-5.6-luna"],
                    "providers": {"gpt-5.6-luna": "codex"},
                }
            case "session_settings":
                assert params == {"session_id": "root"}
                result = {"model": "gpt-5.6-luna", "approval_mode": self.approval_mode}
            case "set_settings":
                assert params == {
                    "session_id": "root",
                    "model": "gpt-5.6-luna",
                    "approval_mode": "allow",
                }
                self.approval_mode = params["approval_mode"]
                result = {"model": params["model"], "approval_mode": self.approval_mode}
            case "hello":
                assert "notification_context_v1" in params["features"]
                self.negotiated = [f for f in self.optional if f in params["features"]]
                result = {
                    "protocol_version": self.version,
                    "instance_id": "main-peer",
                    "enforce_approvals": self.enforce,
                    "default_approval_mode": "allow",
                    "capabilities": {
                        "features": [
                            *FEATURES,
                            *self.z2_features,
                            *self.extra_features,
                            *self.negotiated,
                        ],
                        "requests": self.z2_requests,
                    },
                }
            case "mcp_server_list":
                assert params == {"scope": "effective"}
                result = {"data": {"items": self.mcp_servers}}
            case "new_session" | "resume":
                assert params["session_tree_budget_window"] == TEST_WINDOW
                if method == "new_session":
                    identity = {
                        k: v
                        for k, v in params.items()
                        if k not in ("mcp_bindings", "host_commands")
                    }
                    prior = self.operations.setdefault(params["operation_id"], identity)
                    assert prior == identity
                    self.create_duplicates.append(prior is not identity)
                else:
                    assert params["session_id"] == "root" and self.operations
                assert params["session_tree_budget"] == TEST_BUDGET
                result = {
                    "session": {
                        "session_id": "root",
                        "project_id": "p_main",
                        "tool_allow": None,
                        "tool_deny": [],
                    },
                    "session_tree_budget_window": budget_snapshot(
                        self.tokens, day=self.day
                    ),
                }
                if method == "new_session":
                    result["duplicate"] = self.create_duplicates[-1]
            case "project_init":
                assert set(params) == {"directory"}
                result = {"data": {"project_id": "p_main", "created": False}}
            case "status":
                assert params == {"session_id": "root"}
                result = {
                    "session_tree_budget_window": budget_snapshot(
                        self.tokens, day=self.day
                    )
                }
            case "delivery_status":
                assert set(params) == {"delivery_id"}
                result = {
                    **params,
                    "status": "delivered"
                    if params["delivery_id"] in self.delivered
                    else "unknown",
                }
            case "send":
                assert set(params) == {
                    "session_id",
                    "delivery_id",
                    "text",
                    "host_context",
                }
                envelope = params["host_context"]
                assert envelope["label"] == "channel event"
                assert envelope["data"]["kind"] == "channel_event"
                self.envelopes.append(envelope)
                delivery = params["delivery_id"]
                assert params["session_id"] == "root" and delivery not in self.delivered
                assert self.calls[-2] == (
                    "delivery_status",
                    {"delivery_id": delivery},
                ) or any(
                    method == "delivery_status" and value == {"delivery_id": delivery}
                    for method, value in self.calls[:-1]
                )
                if self.on_send:
                    self.on_send(delivery)
                self.delivered.add(delivery)
                self.sends.append(delivery)
                turn = f"delivery-{delivery}"
                self.history.extend(
                    [
                        *delivery_rows(turn, delivery),
                        main_reply(turn, params["text"]),
                        main_end(turn),
                    ]
                )
                result = {"accepted": True, "session_id": "root"}
            case "session_history_and_subscribe" | "session_history":
                end = (
                    len(self.history)
                    if method.endswith("subscribe")
                    else params["before"]
                )
                validator = {
                    "end": len(self.history),
                    "entry_id": self.history[-1]["id"] if self.history else None,
                    "repair_generation": None,
                }
                if method == "session_history":
                    assert params["history_validator"] == validator
                start = max(0, end - 2)
                result = {
                    "messages": self.history[start:end],
                    "next_before": start or None,
                    "history_validator": validator,
                }
                if method.endswith("subscribe"):
                    self.streams += 1
                    result.update(
                        replay={
                            "stream_id": f"stream-{self.streams}",
                            "history_seq": 0,
                        },
                        status={
                            "state": "running"
                            if (self.hold_turn or self.running_turn)
                            else "idle",
                            "pending_approvals": [],
                            "pending_approvals_truncated": False,
                        },
                    )
            case "notification_context_register":
                assert (
                    {"session_id", "work", "context", "correlation_key"}
                    <= set(params)
                    <= {
                        "session_id",
                        "work",
                        "context",
                        "correlation_key",
                        "ttl_seconds",
                    }
                )
                if self.on_register:
                    self.on_register(params)
                if self.retired:
                    return {
                        "error": {
                            "code": -32005,
                            "data": {"code": "notification_context_work_retired"},
                        }
                    }
                prior = self.registrations.setdefault(params["work"]["id"], params)
                assert prior == params
                result = {
                    k: params[k] for k in ("session_id", "work", "correlation_key")
                }
                result.update(
                    accepted=True,
                    duplicate=prior is not params,
                    expires_at="2026-12-22T12:00:00.000Z",
                    status="registered",
                )
                if self.terminal_source:
                    result.update(
                        status="terminal_associated",
                        source={"notification_id": self.terminal_source},
                    )
            case _:
                raise AssertionError(f"unexpected RPC {method}")
        return {"result": result}


def main_reply(turn, text):
    return {
        "id": f"reply-{turn}",
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
    }


def main_end(turn):
    return {
        "id": f"end-{turn}",
        "role": "system",
        "event": "served_turn_end",
        "data": {"turn_id": turn, "reason": "completed"},
    }


def association_row(owner, items):
    return {
        "id": f"{owner}:notification_context_associated",
        "role": "system",
        "event": "notification_context_associated",
        "data": {"items": items},
    }


def main_wake(turn, items=None, *, count=1, start=True):
    cause = [
        {
            "kind": "agent_completion"
            if items and items[0]["work"]["kind"] == "child_run"
            else "task_exited",
            "notification_id": f"{turn}-{i}",
        }
        for i in range(count)
    ]
    rows = [
        {
            "id": entry["notification_id"],
            "role": "system",
            "notification": {"kind": entry["kind"]},
        }
        for entry in cause
    ]
    if start:
        rows.insert(
            0,
            {
                "id": f"start-{turn}",
                "role": "system",
                "event": "turn_start",
                "data": {"turn": 1, "turn_id": turn, "cause": cause},
            },
        )
    # zeta stages notification context as a role-system harness_notice.
    rows.append({"id": f"staged-{turn}", "role": "system", "content": []})
    if items is not None:
        rows.append(
            association_row(
                f"staged-{turn}",
                [
                    item | {"source": {"notification_id": f"{turn}-{i}"}}
                    for i, item in enumerate(items)
                ],
            )
        )
    return [*rows, main_reply(turn, turn), main_end(turn)]


def run_peer(tmp_path, test, peer_factory=MainPeer, *, hang_guard=10):
    async def run():
        # CI's pytest tmp path can exceed the macOS socket length limit.
        path = tmp_path.parent.parent / f"z-{uuid4().hex[:8]}"
        path.mkdir(mode=0o700)
        peer = peer_factory()
        connections = {}

        async def handle(reader, writer):
            connections[asyncio.current_task()] = writer
            await peer.handle(reader, writer)

        try:
            async with await asyncio.start_unix_server(handle, path / "s"):
                try:
                    async with asyncio.timeout(hang_guard):
                        await test(peer, path / "s")
                finally:
                    # A failed test can leave a client connected; the server
                    # close would then wait for its handler forever.
                    for task, writer in connections.items():
                        task.cancel()
                        writer.close()
                    await asyncio.gather(*connections, return_exceptions=True)
        finally:
            (path / "s").unlink(missing_ok=True)
            path.rmdir()

    asyncio.run(run())


async def open_root(peer, path, main):
    await runner_for(main, path).run(until_idle())
    assert (await main.checkpoint())["session_id"] == "root"
    peer.calls.clear()
    stub_admission(main)


@pytest.mark.parametrize(
    "gate",
    [
        *MAIN_FEATURES,
        "requests-missing",
        "requests-malformed",
        "features-missing",
        "features-malformed",
        "method",
        "version",
        "policy",
        "mcp",
        "storage-epoch",
    ],
)
def test_main_runner_blocks_without_deliveries(tmp_path, caplog, gate):
    class GatePeer(MainPeer):
        def apply(self, method, params):
            response = super().apply(method, params)
            if method == "hello":
                info = response["result"]
                caps = info["capabilities"]
                if gate in MAIN_FEATURES:
                    caps["features"].remove(gate)
                elif gate == "storage-epoch":  # a home below tool timing's epoch
                    caps["features"].remove("tool_timing_v1")
                    info["storage_upgrade"] = {
                        "home_epoch": 18,
                        "target_epoch": 19,
                        "unavailable_features": ["tool_timing_v1"],
                        "command": "zeta storage-format advance",
                    }
                elif gate.endswith("-missing"):
                    caps.pop(gate.split("-")[0])
                elif gate.endswith("-malformed"):
                    caps[gate.split("-")[0]] = [None]
                elif gate == "method":
                    caps["requests"] = []
                elif gate == "version":
                    info["protocol_version"] = "1.1"
                elif gate == "policy":
                    info["enforce_approvals"] = True
            if method == "mcp_server_list" and gate == "mcp":
                response["result"]["data"]["items"] = []
            return response

    async def test(peer, path):
        main = await MainThread.open()
        await main.enqueue(inbound("queued"))
        await main.enqueue(inbound("queued-sms", channel="imessage"))
        for _ in range(2):
            await runner_for(await MainThread.open(), path).run(until_idle())
            await asyncio.wait_for(peer.closed.wait(), 5)
            checkpoint = await main.checkpoint()
            assert checkpoint["block"] == {
                "policy": "policy_mismatch",
                "mcp": "mcp_unavailable",
            }.get(gate, "protocol_mismatch")
            assert checkpoint["session_id"] is None
        assert rows("SELECT state FROM main_thread_events") == [{"state": "queued"}] * 2
        assert not (dict(peer.calls).keys() - {"hello", "mcp_server_list"})
        assert not rows("SELECT * FROM main_thread_outbound")
        assert not rows("SELECT * FROM audit_events")
        advance = "storage-format advance for tool timing" in caplog.text
        assert advance == (gate == "storage-epoch"), "the log names the gate"

    run_peer(tmp_path, test, GatePeer)


def test_extra_enabled_mcp_server_does_not_block_the_main_thread(tmp_path):
    # NM-260: the operator's servers from the tools view sit beside `nm`.
    async def test(peer, path):
        peer.mcp_servers.append(
            {"name": "linear", "scope": "user", "enabled": True, "trusted": True}
        )
        main = await MainThread.open()
        await open_root(peer, path, main)
        queued = await main.enqueue(inbound("with an extra server"))
        await runner_for(main, path).run(until_idle())
        assert (await main.checkpoint())["block"] is None
        assert peer.sends == [queued.delivery_id]

    run_peer(tmp_path, test)


RPC_FAULTS = ("cancel-before", "suspend", "success-cancel", "before", "after")


async def interrupt_rpc(peer, runner, monkeypatch, method, fault, *, on_suspend=None):

    call = Client.call
    hit = False

    async def cancel_at_call(client, name, **params):
        nonlocal hit
        if name == method and fault == "cancel-before":
            hit = True
            await cancel_here()
        result = await call(client, name, **params)
        if name == method and fault == "success-cancel":
            hit = True
            await cancel_here()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Client, "call", cancel_at_call)
        if fault in ("before", "after", "suspend"):
            peer.fault = (method, fault)
        task = asyncio.create_task(runner.run(until_idle()))
        try:
            if fault == "suspend":
                await asyncio.wait_for(peer.fault_hit.wait(), 5)
                if on_suspend:
                    on_suspend()
                task.cancel()
            if fault in ("before", "after"):
                await asyncio.wait_for(task, 5)
                assert (await runner.thread.checkpoint())[
                    "block"
                ] == "stream_interrupted"
            else:
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 5)
                assert (await runner.thread.checkpoint())["block"] is None
            assert hit or peer.fault_hit.is_set()
        finally:
            peer.release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    await assert_runner_closed(peer, runner)


async def cancel_here():
    asyncio.current_task().cancel()
    await asyncio.sleep(0)


async def assert_runner_closed(peer, runner):
    await asyncio.wait_for(peer.closed.wait(), 5)
    assert peer.clients == 0
    assert not runner.lock.locked()
    assert not any(
        task.get_coro().__qualname__ == "Client._read" for task in asyncio.all_tasks()
    )


@pytest.mark.parametrize("fault", RPC_FAULTS)
@pytest.mark.parametrize(
    "method",
    [
        "hello",
        "mcp_server_list",
        "resume",
        "session_history_and_subscribe",
        "session_history",
        "delivery_status",
        "send",
    ],
)
def test_main_runner_reconciles_fifo_after_interruption(
    tmp_path, monkeypatch, method, fault
):

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        # Force a page fetch before claim, even without an earlier delivery.
        peer.history.extend(main_wake("earlier-wake"))
        first = await main.enqueue(inbound("first", channel="imessage", route="direct"))
        second = await main.enqueue(inbound("second", stamp=1))
        await interrupt_rpc(peer, runner_for(main, path), monkeypatch, method, fault)
        committed_send = method == "send" and fault in ("success-cancel", "after")
        assert peer.sends == ([first.delivery_id] if committed_send else [])
        if method in ("delivery_status", "send"):
            active = await main.active()
            assert (active.id, active.delivery_id, active.state) == (
                first.id,
                first.delivery_id,
                "dispatching",
            )
        else:
            assert await main.active() is None
        assert not rows("SELECT id FROM main_thread_outbound")
        main = await MainThread.open()
        runner = runner_for(main, path)
        await runner.run(until_idle())
        await assert_runner_closed(peer, runner)
        assert peer.sends == [first.delivery_id, second.delivery_id]
        assert rows("SELECT id,state FROM main_thread_events ORDER BY seq") == [
            {"id": item.id, "state": "completed"} for item in (first, second)
        ]
        assert (await main.checkpoint())["block"] is None
        assert len(rows("SELECT id FROM messages")) == 5
        out = await main.next_outbound("imessage")
        assert (out.event_id, out.external_thread, out.payload) == (
            first.id,
            "direct",
            "input first",
        )
        assert await main.next_outbound("web") is None  # D5: web has no outbox
        assert not await main.ack_outbound("web", out.id)
        assert await main.ack_outbound("imessage", out.id)
        snapshot = rows("SELECT * FROM main_thread_outbound ORDER BY id")
        await runner.run(until_idle())
        await assert_runner_closed(peer, runner)
        assert await main.next_outbound("imessage") is None
        assert rows("SELECT * FROM main_thread_outbound ORDER BY id") == snapshot
        assert len(rows("SELECT id FROM messages")) == 5
        assert not rows("SELECT * FROM audit_events")

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("fault", (*RPC_FAULTS, None))
def test_main_runner_z2_registration_replays_once(tmp_path, monkeypatch, fault):

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        source = await main.enqueue(inbound("source", channel="imessage"))
        await main.cancel(
            source.id, channel="web", expect="queued"
        )  # No input dispatch in this registration test.
        runner = runner_for(main, path)
        work = {"kind": "background_task", "id": "task-0123456789ab"}
        cause = await runner.register_cause(
            source.id, work=work, context={"data": "private"}, ttl_seconds=60
        )
        assert (
            await runner.register_cause(
                source.id, work=work, context={"data": "private"}, ttl_seconds=60
            )
            == cause
        )
        assert not peer.calls

        def before_registration(request):
            assert request == {
                "session_id": "root",
                "work": work,
                "correlation_key": cause,
                "context": {"data": "private"},
                "ttl_seconds": 60,
            }
            assert rows(
                "SELECT event_id,channel,external_thread,state FROM main_thread_causes"
            ) == [
                {
                    "event_id": source.id,
                    "channel": "imessage",
                    "external_thread": "owner",
                    "state": "pending",
                }
            ]
            if not peer.history:
                # The claim is already durable before the local RPC acknowledgement.
                peer.history.extend(
                    main_wake("registered", [{"work": work, "correlation_key": cause}])
                )

        peer.on_register = before_registration
        if fault:
            await interrupt_rpc(
                peer, runner, monkeypatch, "notification_context_register", fault
            )
            assert rows("SELECT state FROM main_thread_causes") == [
                {"state": "pending"}
            ]
            assert not rows("SELECT id FROM messages")
            assert len(peer.registrations) == (fault in ("success-cancel", "after"))
        for _ in range(2):
            main = await MainThread.open()
            await runner_for(main, path).run(until_idle())
            assert (await main.checkpoint())["block"] is None
        assert rows("SELECT state FROM main_thread_causes") == [{"state": "accepted"}]
        assert len(peer.registrations) == 1
        assert len(rows("SELECT * FROM main_thread_wakes")) == 1
        out = await main.next_outbound("imessage")
        assert out.event_id == source.id and out.payload == "registered"
        assert await main.next_outbound("web") is None
        assert rows("SELECT text FROM messages") == [{"text": "registered"}]
        assert rows("SELECT id FROM main_thread_events") == [{"id": source.id}]
        assert not rows("SELECT * FROM audit_events")
        assert not peer.sends

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize(
    "case",
    ["unknown", "malformed", "mixed", "partial", "retired", "same-route", "reverse"],
)
def test_main_runner_z2_routes_only_proven_causes(tmp_path, case):

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        runner = runner_for(main, path)
        items = []
        for i in range(2):
            event = inbound(
                i, channel="imessage" if i == 0 or case == "same-route" else "web"
            )
            if i == 1:
                event = replace(
                    event,
                    presentation=Presentation(
                        format="plain_text", verbosity="short", max_chunk_chars=480
                    ),
                )
            receipt = await main.enqueue(event)
            await main.cancel(
                receipt.id, channel="web", expect="queued"
            )  # Only replay notification work in this test.
            work = {"kind": "child_run", "id": f"root:{i + 1}"}
            cause = await runner.register_cause(
                receipt.id, work=work, context={"data": None}
            )
            items.append({"work": work, "correlation_key": cause})
        if case == "unknown":
            items[1]["correlation_key"] = "unknown"
        if case == "malformed":
            items[1]["context"] = {"data": "not a public field"}
        if case == "retired":
            peer.retired = True
            items = None
        if case == "partial":
            items = items[:1]
        if case == "reverse":
            peer.history.extend(main_wake("second", items[1:]))
            peer.history.extend(main_wake("first", items[:1]))
        else:
            peer.history.extend(main_wake("completion", items, count=2))
        for _ in range(2):
            await runner_for(await MainThread.open(), path).run(until_idle())
        wake = rows(
            "SELECT event_id,format,verbosity,max_chunk_chars FROM main_thread_wakes ORDER BY rowid"
        )
        if case == "same-route":
            out = await main.next_outbound("imessage")
            assert out.presentation == Presentation(
                format="plain_text", verbosity="short", max_chunk_chars=480
            )
        elif case == "reverse":
            assert await main.next_outbound("web") is None
            assert (await main.next_outbound("imessage")).payload == "first"
        else:
            assert not await main.next_outbound("imessage")
            assert not await main.next_outbound("web")
            assert wake == [
                {
                    "event_id": None,
                    "format": None,
                    "verbosity": None,
                    "max_chunk_chars": None,
                }
            ]
            assert rows("SELECT text FROM messages") == [{"text": "completion"}]
        assert not rows("SELECT * FROM audit_events")
        assert len(rows("SELECT id FROM main_thread_events")) == 2
        assert not peer.sends
        if case == "retired":
            assert (
                rows("SELECT state FROM main_thread_causes")
                == [{"state": "retired"}] * 2
            )
            assert (await main.checkpoint())["block"] == None

    run_peer(tmp_path, test, MainPeer)


def test_foreground_turn_keeps_reply_with_unsettled_notification(tmp_path):
    class MidTurnNotificationPeer(MainPeer):
        """A child completion is appended to the root log while a turn runs."""

        def apply(self, method, params):
            result = super().apply(method, params)
            if method == "send":
                end = self.history.pop()
                self.history.append(
                    {
                        "id": "notice-1",
                        "role": "system",
                        "notification": {"kind": "task_exited"},
                    }
                )
                self.history.append(end)
            return result

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("hi", channel="imessage"))
        await runner_for(main, path).run(until_idle())
        assert peer.sends == [item.delivery_id]
        assert rows("SELECT state FROM main_thread_events") == [{"state": "completed"}]
        assert rows("SELECT event_id,channel FROM main_thread_outbound") == [
            {"event_id": item.id, "channel": "imessage"}
        ], "the delivery's own reply must be texted back"
        assert not rows("SELECT * FROM main_thread_wakes")

    run_peer(tmp_path, test, MidTurnNotificationPeer)


def test_main_runner_replays_after_live_terminal(tmp_path):

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        queued = await main.enqueue(inbound("after wake"))
        peer.history.extend(main_wake("uncorrelated"))
        peer.hold_turn = True
        await runner_for(main, path).run(until_idle())
        methods = [method for method, _ in peer.calls]
        assert (
            methods[: methods.index("send")].count("session_history_and_subscribe") == 2
        )
        assert peer.sends == [queued.delivery_id]
        assert rows("SELECT text FROM messages ORDER BY rowid") == [
            {"text": "uncorrelated"},
            {"text": "input after wake"},
            {"text": "input after wake"},
        ]
        assert not rows("SELECT id FROM main_thread_outbound")

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("fault", ["cancel-before", "suspend", "before"])
def test_main_runner_socket_connect_cleanup(tmp_path, monkeypatch, fault):

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        receipt = await main.enqueue(inbound("connect"))
        hit = asyncio.Event()

        async def connect(*args, **kwargs):
            hit.set()
            if fault == "before":
                raise OSError("connection refused")
            if fault == "cancel-before":
                await cancel_here()
            await asyncio.wait_for(asyncio.Event().wait(), 5)

        runner = runner_for(main, path)
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "open_unix_connection", connect)
            task = asyncio.create_task(runner.run(until_idle()))
            try:
                await asyncio.wait_for(hit.wait(), 5)
                if fault == "before":
                    await asyncio.wait_for(task, 5)
                    assert (await main.checkpoint())["block"] == "socket_unavailable"
                else:
                    if fault == "suspend":
                        task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 5)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        # Connect has no durable peer effect (c/e not applicable).
        assert not peer.calls
        assert await main.active() is None
        await assert_runner_closed(peer, runner)
        await runner_for(await MainThread.open(), path).run(until_idle())
        assert peer.sends == [receipt.delivery_id]

    run_peer(tmp_path, test, MainPeer)


def test_main_runner_drains_100_fifo_one_active_with_exact_and_changed_duplicates(
    tmp_path,
):

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        receipts = []
        for i in range(100):
            event = inbound(
                i, stamp=(99 - i) // 2, channel="imessage" if i % 2 else "web"
            )
            first, exact = await asyncio.gather(
                main.enqueue(event), main.enqueue(event)
            )
            assert first == exact
            assert (
                await main.enqueue(
                    replace(event, sent_at=inbound(i, stamp=-1).sent_at, text="changed")
                )
                == first
            )
            receipts.append(first)
        expected = sorted(range(100), key=lambda i: ((99 - i) // 2, i))
        sent = []

        def on_send(delivery):
            assert rows(
                "SELECT delivery_id FROM main_thread_events WHERE state IN ('dispatching','running')"
            ) == [{"delivery_id": delivery}]
            assert rows("SELECT COUNT(*) AS n FROM main_thread_terminals") == [
                {"n": len(sent)}
            ]
            sent.append(delivery)

        peer.on_send = on_send
        runner = runner_for(main, path)
        # One controller at a time, even under multiple explicit scheduler wakes.
        await asyncio.gather(*(runner.run(until_idle()) for _ in range(3)))
        await assert_runner_closed(peer, runner)
        assert sent == peer.sends == [receipts[i].delivery_id for i in expected]
        assert rows(
            "SELECT event_id,payload FROM main_thread_outbound ORDER BY seq"
        ) == [
            {"event_id": receipts[i].id, "payload": f"input {i}"}
            for i in expected
            if i % 2
        ]
        assert len(rows("SELECT id FROM messages")) == 200
        assert not rows("SELECT id FROM main_thread_wakes")

    # A hang guard only: the drain replays the whole history after each of the
    # 100 turns (thousands of 2-row pages), 2 s here, over 10 s on a loaded CI
    # worker.
    run_peer(tmp_path, test, MainPeer, hang_guard=120)


@pytest.mark.parametrize("case", ["delivery", "z2"])
@pytest.mark.parametrize("fault", RPC_FAULTS)
def test_main_runner_live_receive_replays_terminal(tmp_path, monkeypatch, case, fault):

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        source = await main.enqueue(
            inbound("source", channel="imessage", route="direct")
        )
        runner = runner_for(main, path)
        if case == "z2":
            await main.cancel(source.id, channel="web", expect="queued")
            work = {"kind": "child_run", "id": "root:1"}
            cause = await runner.register_cause(
                source.id, work=work, context={"data": None}
            )
            terminal_rows = main_wake(
                "wake", [{"work": work, "correlation_key": cause}]
            )
        else:
            await main.claim_next()
            peer.delivered.add(source.delivery_id)
            terminal_rows = [
                *delivery_rows("turn", source.delivery_id),
                main_reply("turn", "done"),
                main_end("turn"),
            ]
        peer.history.extend(terminal_rows[:-1])
        peer.running_turn = True
        waiting = asyncio.Event()
        receive = asyncio.Queue.get

        async def get(queue):
            waiting.set()
            if fault == "cancel-before":
                await cancel_here()
            frame = await receive(queue)
            if fault == "success-cancel":
                assert frame["event"] == "agent_end"
                await cancel_here()
            return frame

        with monkeypatch.context() as patch:
            patch.setattr(asyncio.Queue, "get", get)
            task = asyncio.create_task(runner.run(until_idle()))
            try:
                await asyncio.wait_for(waiting.wait(), 5)
                # New input during a turn/wake must not steer, refuse or be sent early.
                queued = await main.enqueue(inbound("next", stamp=1))
                assert not peer.sends
                assert not rows("SELECT id FROM messages")
                assert (await main.checkpoint())["cursor"] is None
                if fault in ("success-cancel", "after"):
                    peer.history.append(terminal_rows[-1])
                    peer.running_turn = False
                if fault == "success-cancel":
                    await peer.live_terminal()
                elif fault == "suspend":
                    task.cancel()
                elif fault in ("before", "after"):
                    peer.writer.close()
                if fault in ("before", "after"):
                    await asyncio.wait_for(task, 5)
                    assert (await main.checkpoint())["block"] == "stream_interrupted"
                else:
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 5)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)
        assert not peer.sends
        assert (await main.checkpoint())["cursor"] is None
        if peer.running_turn:
            peer.history.append(terminal_rows[-1])
            peer.running_turn = False
        main = await MainThread.open()
        restarted = runner_for(main, path)
        await restarted.run(until_idle())
        out = await main.next_outbound("imessage")
        assert (out.event_id, out.external_thread, out.payload) == (
            source.id,
            "direct",
            "done" if case == "delivery" else "wake",
        )
        assert await main.next_outbound("web") is None
        assert peer.sends == [queued.delivery_id]
        assert (await main.checkpoint())["block"] is None
        snapshot = rows("SELECT id,event_id FROM main_thread_outbound ORDER BY id")
        await restarted.run(until_idle())
        await assert_runner_closed(peer, restarted)
        assert (
            rows("SELECT id,event_id FROM main_thread_outbound ORDER BY id") == snapshot
        )
        assert len(rows("SELECT id FROM main_thread_wakes")) == (case == "z2")
        assert not rows("SELECT * FROM audit_events")

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("fault", RPC_FAULTS)
def test_main_runner_terminal_commit_and_next_claim(tmp_path, monkeypatch, fault):

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        first = await main.enqueue(inbound("first", channel="imessage"))
        after = await main.enqueue(inbound("after", stamp=1))
        runner = runner_for(main, path)
        project = main.project
        project_turn = main_thread._project_turn
        entered, release = asyncio.Event(), Event()
        loop = asyncio.get_running_loop()

        def project_suspended(*args):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            project_turn(*args)

        async def project_terminal(session, cursor, turns, next_cursor, running):
            if not turns:
                return await project(session, cursor, turns, next_cursor, running)
            if fault == "cancel-before":
                await cancel_here()
            if fault == "before":
                raise sqlite3.OperationalError("projection unavailable")
            await project(session, cursor, turns, next_cursor, running)
            if fault == "success-cancel":
                await cancel_here()
            if fault == "after":
                raise sqlite3.OperationalError("local commit result lost")

        with monkeypatch.context() as patch:
            patch.setattr(main, "project", project_terminal)
            if fault == "suspend":
                patch.setattr(main_thread, "_project_turn", project_suspended)
            task = asyncio.create_task(runner.run(until_idle()))
            try:
                if fault == "suspend":
                    await asyncio.wait_for(entered.wait(), 5)
                    task.cancel()
                    await asyncio.sleep(0)
                    assert runner.lock.locked() and not task.done()
                    assert not rows("SELECT id FROM messages")
                    release.set()
                if fault in ("before", "after"):
                    await asyncio.wait_for(task, 5)
                    assert (await main.checkpoint())[
                        "block"
                    ] == "reconciliation_invalid"
                else:
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 5)
            finally:
                release.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)
        committed = fault in ("suspend", "success-cancel", "after")
        assert bool((await main.checkpoint())["cursor"]) is committed
        assert len(rows("SELECT id FROM main_thread_outbound")) == committed
        assert len(rows("SELECT id FROM messages")) == 2 * committed
        assert peer.sends == [first.delivery_id]
        assert rows("SELECT state FROM main_thread_events WHERE id=?", (after.id,)) == [
            {"state": "queued"}
        ]
        prior = await main.next_outbound("imessage")
        main = await MainThread.open()
        restarted = runner_for(main, path)
        await restarted.run(until_idle())
        await assert_runner_closed(peer, restarted)
        assert peer.sends == [first.delivery_id, after.delivery_id]
        assert (await main.next_outbound("imessage")).event_id == first.id
        if committed:
            assert await main.next_outbound("imessage") == prior
        assert await main.next_outbound("web") is None
        assert len(rows("SELECT id FROM main_thread_outbound")) == 1
        assert len(rows("SELECT id FROM messages")) == 4
        assert (await main.checkpoint())["block"] is None

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("phase", ["before-register", "while-suspended"])
def test_main_runner_stage_first_does_not_forge_route(tmp_path, monkeypatch, phase):

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        source = await main.enqueue(
            inbound("source", channel="imessage", route="direct")
        )
        runner = runner_for(main, path)
        await runner.run(
            until_idle()
        )  # Establish the actual source event; ack only its own reply.
        await assert_runner_closed(peer, runner)
        assert await main.ack_outbound(
            "imessage", (await main.next_outbound("imessage")).id
        )
        cause = await runner.register_cause(
            source.id,
            work={"kind": "child_run", "id": "root:1"},
            context={"data": None},
        )
        original_events = rows("SELECT * FROM main_thread_events")
        original_outbound = rows("SELECT * FROM main_thread_outbound")

        def stage():
            peer.history.extend(main_wake("stage-first"))
            peer.retired = True

        if phase == "while-suspended":
            await interrupt_rpc(
                peer,
                runner,
                monkeypatch,
                "notification_context_register",
                "suspend",
                on_suspend=stage,
            )
        else:
            stage()
        wakes = None
        for _ in range(2):
            main = await MainThread.open()
            restarted = runner_for(main, path)
            await restarted.run(until_idle())
            await assert_runner_closed(peer, restarted)
            assert (await main.checkpoint())["block"] is None
            assert rows("SELECT id,state FROM main_thread_causes") == [
                {"id": cause, "state": "retired"}
            ]
            assert rows(
                "SELECT id FROM messages WHERE role='assistant' AND text='stage-first'"
            )
            assert len(rows("SELECT id FROM messages")) == 3
            assert rows("SELECT * FROM main_thread_events") == original_events
            assert rows("SELECT * FROM main_thread_outbound") == original_outbound
            assert not await main.next_outbound("imessage")
            assert not await main.next_outbound("web")
            assert not rows("SELECT * FROM audit_events")
            snapshot = rows("SELECT id,event_id FROM main_thread_wakes")
            assert len(snapshot) == 1
            assert snapshot[0]["event_id"] is None
            assert wakes is None or snapshot == wakes
            wakes = snapshot
        later = await restarted.enqueue(inbound("later"))
        await runner_for(main, path).run(until_idle())
        assert peer.sends == [source.delivery_id, later.delivery_id]
        assert not peer.registrations

    run_peer(tmp_path, test, MainPeer)


class StopPeer(MainPeer):
    """Holds each sent turn open; `abort` runs `on_abort`, then turn_aborted."""

    def __init__(self):
        super().__init__()
        self.keep = 2  # rows of a held send: its acceptance and its input
        self.seq = 0
        self.on_abort = None
        self.abort_end = None  # an Event that holds turn_aborted until set
        self.sent = asyncio.Event()
        self.registered = asyncio.Event()
        self.skip = None  # a conditional abort's `skipped` reply, when set

    def apply(self, method, params):
        if method == "abort":
            expected = params.get("expected_delivery_id")
            if expected is not None and ABORT_EXPECTED not in self.negotiated:
                return {"error": {"code": -32602, "message": "invalid params"}}
            assert params == {"scope": "foreground"} | (
                {"expected_delivery_id": expected} if expected else {}
            )
            self.running_turn = False
            if self.on_abort:
                self.on_abort()
            # A skipped abort cancels nothing: the running turn ends on its own.
            end = "agent_end" if self.skip else "turn_aborted"
            loop = asyncio.get_running_loop()
            loop.call_soon(lambda: loop.create_task(self.end_aborted(end)))
            if self.skip:
                return {"result": {"aborted": False, "skipped": self.skip}}
            return {"result": {"aborted": True}}
        result = super().apply(method, params)
        if method == "send":
            del self.history[self.keep - 4 :]
            self.running_turn = True
            self.sent.set()
        if method == "session_history_and_subscribe":
            self.seq = 0
        if method == "notification_context_register":
            self.registered.set()
        return result

    async def end_aborted(self, event="turn_aborted"):
        if self.abort_end:
            await asyncio.wait_for(self.abort_end.wait(), 10)
        await self.push(event)

    async def push(self, event, **fields):
        self.seq += 1
        await self.write(
            self.writer,
            {
                "jsonrpc": "2.0",
                "method": "event",
                "params": {
                    "event": event,
                    "seq": self.seq,
                    "session_id": "root",
                    "stream_id": f"stream-{self.streams}",
                    **fields,
                },
            },
        )


def ended_turn(turn, reason, reply=None):
    end = main_end(turn)
    end["data"]["reason"] = reason
    return [main_reply(turn, reply), end] if reply else [end]


def aborts(peer):
    return [params for method, params in peer.calls if method == "abort"]


def wake_rows():
    return rows("SELECT event_id FROM main_thread_wakes ORDER BY rowid")


def outbound():
    return rows(
        "SELECT event_id,channel,payload FROM main_thread_outbound ORDER BY seq"
    )


@pytest.mark.parametrize("requester", ["web", "imessage", "imessage-then-web"])
def test_abort_at_reconnect_uses_owner_and_q5_notice(tmp_path, requester):
    """D3 (b): the owner proves the running delivery, even after an orphan wake."""

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("long", channel="imessage"))
        assert (await main.claim_next()).id == item.id
        turn = f"delivery-{item.delivery_id}"
        peer.delivered.add(item.delivery_id)
        peer.running_turn = True
        peer.history.extend(
            [turn_start("orphan"), *delivery_rows(turn, item.delivery_id)]
        )
        for channel in requester.split("-then-"):
            assert await main.cancel(
                item.id, channel=channel, external_thread="owner", expect="running"
            )
        peer.on_abort = lambda: peer.history.extend(
            ended_turn(turn, "user_stop", "partial")
        )
        by = "imessage" if requester == "imessage" else "web"
        for _ in range(3):  # then a restart and a duplicate replay
            runner = runner_for(await MainThread.open(), path)
            await asyncio.wait_for(runner.run(until_idle()), 10)
            await assert_runner_closed(peer, runner)
            assert aborts(peer) == [{"scope": "foreground"}], "sent once"
            assert outbound() == [
                {
                    "event_id": item.id,
                    "channel": "imessage",
                    "payload": "stopped from web" if by == "web" else "partial",
                }
            ]
            assert await main.ended(item.id) == {
                "event_id": item.id,
                "channel": "imessage",
                "reason": "user_stop",
                "requested_by": by,
            }
            assert rows("SELECT text FROM messages WHERE role='assistant'") == [
                {"text": "partial"}
            ]
            assert (await main.checkpoint())["block"] is None
        assert not rows("SELECT * FROM main_thread_aborts")

    run_peer(tmp_path, test, StopPeer)


@pytest.mark.parametrize("second_wake", [False, True], ids=["once", "second-wake"])
def test_abort_waits_for_live_echo_and_delivery_turn_start(tmp_path, second_wake):
    """D3 (a): live proof is the echo, then a turn_start with a null cause.

    A local wake between the abort reply and the terminal (a second stop
    press) sends no second abort: it could cancel a following wake turn.
    """

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        peer.keep = 1  # the join shows only the acceptance, not the input
        item = await main.enqueue(inbound("live"))
        turn = f"delivery-{item.delivery_id}"
        runner = runner_for(await MainThread.open(), path)
        waiting, checked = asyncio.Event(), asyncio.Event()
        wait, check = runner._wait_for_turn, runner._abort_if_proven

        async def wait_for_turn(*args):
            waiting.set()
            await wait(*args)

        async def abort_if_proven(*args):
            await check(*args)
            checked.set()

        runner._wait_for_turn = wait_for_turn
        runner._abort_if_proven = abort_if_proven

        def finish():
            user = delivery_rows(turn, item.delivery_id)[0]
            peer.history.extend([user, *ended_turn(turn, "user_stop", "partial")])

        peer.on_abort = finish
        task = asyncio.create_task(runner.run(until_idle()))
        try:
            await asyncio.wait_for(waiting.wait(), 10)
            checked.clear()
            await asyncio.wait_for(
                runner.cancel(item.id, channel="web", expect="running"), 10
            )
            await asyncio.wait_for(checked.wait(), 10)
            assert not aborts(peer), "no proof yet"
            await peer.push("user_message", delivery_id=item.delivery_id, mode="send")
            data = {"turn": 1, "cause": None, "turn_id": turn}
            if second_wake:
                peer.abort_end = asyncio.Event()
            checked.clear()
            await peer.push("turn_start", data=data)
            if second_wake:
                await asyncio.wait_for(checked.wait(), 10)
                assert aborts(peer) == [{"scope": "foreground"}]
                checked.clear()
                await asyncio.wait_for(
                    runner.cancel(item.id, channel="web", expect="running"), 10
                )
                await asyncio.wait_for(checked.wait(), 10)
                peer.abort_end.set()
            await asyncio.wait_for(task, 10)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)
        assert aborts(peer) == [{"scope": "foreground"}]
        assert (await main.ended(item.id))["requested_by"] == "web"
        assert not outbound(), "a web turn has no outbound rows"

    run_peer(tmp_path, test, StopPeer)


@pytest.mark.parametrize("negotiated", [False, True], ids=["pin", "conditional"])
def test_abort_before_send_ack_waits_for_the_ack(tmp_path, monkeypatch, negotiated):
    async def test(peer, path):
        if negotiated:
            peer.optional = [ABORT_EXPECTED]
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("racing"))
        turn = f"delivery-{item.delivery_id}"
        call = Client.call

        async def request_during_send(client, method, **params):
            if method == "send":
                assert await asyncio.wait_for(
                    main.cancel(item.id, channel="web", expect="running"), 10
                )
            return await call(client, method, **params)

        monkeypatch.setattr(Client, "call", request_during_send)
        peer.on_abort = lambda: peer.history.extend(ended_turn(turn, "user_stop"))
        runner = runner_for(await MainThread.open(), path)
        await asyncio.wait_for(runner.run(until_idle()), 10)
        await assert_runner_closed(peer, runner)
        methods = [method for method, _ in peer.calls]
        assert methods.count("abort") == 1
        assert methods.index("send") < methods.index("abort")
        condition = {"expected_delivery_id": item.delivery_id} if negotiated else {}
        assert aborts(peer) == [{"scope": "foreground"} | condition]
        hello = next(params for method, params in peer.calls if method == "hello")
        assert ABORT_EXPECTED in hello["features"], "always requested, optional"
        assert (await main.ended(item.id))["reason"] == "user_stop"
        assert (await main.checkpoint())["block"] is None

    run_peer(tmp_path, test, StopPeer)


@pytest.mark.parametrize(
    "channel,requester",
    [("web", "web"), ("imessage", "web"), ("imessage", "imessage")],
)
def test_conditional_abort_names_the_running_delivery(tmp_path, channel, requester):
    """ZETA-522: no proof needed; one abort names the delivery, once."""

    async def test(peer, path):
        peer.optional = [ABORT_EXPECTED]
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("long", channel=channel))
        await main.claim_next()
        turn = f"delivery-{item.delivery_id}"
        peer.delivered.add(item.delivery_id)
        peer.running_turn = True
        # A wake ran before: no live echo and no replay proof is needed.
        peer.history.extend([*main_wake("w0"), *delivery_rows(turn, item.delivery_id)])
        assert await main.cancel(
            item.id, channel=requester, external_thread="owner", expect="running"
        )
        peer.on_abort = lambda: peer.history.extend(
            ended_turn(turn, "user_stop", "partial")
        )
        for _ in range(3):  # then a restart and a duplicate replay
            runner = runner_for(await MainThread.open(), path)
            await asyncio.wait_for(runner.run(until_idle()), 10)
            await assert_runner_closed(peer, runner)
            assert aborts(peer) == [
                {"scope": "foreground", "expected_delivery_id": item.delivery_id}
            ], "sent once"
            assert (await main.ended(item.id))["reason"] == "user_stop"
            notice = "stopped from web" if requester == "web" else "partial"
            assert outbound() == (
                [{"event_id": item.id, "channel": "imessage", "payload": notice}]
                if channel == "imessage"
                else []
            ), "one notice for an imessage event, none for a web event"
            assert (await main.checkpoint())["block"] is None

    run_peer(tmp_path, test, StopPeer)


@pytest.mark.parametrize("skip", ["other_turn", "no_turn"])
def test_conditional_abort_skipped_keeps_the_replayed_terminal(tmp_path, skip):
    """The delivery's turn ended before zeta handled the abort: nothing is
    cancelled, nothing is retried, and replay decides the outcome."""

    async def test(peer, path):
        peer.optional = [ABORT_EXPECTED]
        peer.skip = skip
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("racing", channel="imessage"))
        await main.claim_next()
        turn = f"delivery-{item.delivery_id}"
        peer.delivered.add(item.delivery_id)
        peer.running_turn = True
        peer.history.extend(delivery_rows(turn, item.delivery_id))
        assert await main.cancel(item.id, channel="web", expect="running")
        # other_turn: a wake started after the delivery's turn ended, and it
        # completes normally. no_turn: nothing runs when zeta handles abort.
        wake = main_wake("w1") if skip == "other_turn" else []
        peer.on_abort = lambda: peer.history.extend(
            [*ended_turn(turn, "completed", "answer"), *wake]
        )
        for _ in range(2):
            runner = runner_for(await MainThread.open(), path)
            await asyncio.wait_for(runner.run(until_idle()), 10)
            await assert_runner_closed(peer, runner)
            assert aborts(peer) == [
                {"scope": "foreground", "expected_delivery_id": item.delivery_id}
            ], "no retry and no other abort"
            assert (await main.ended(item.id))["reason"] == "completed"
            assert outbound() == [
                {"event_id": item.id, "channel": "imessage", "payload": "answer"}
            ], "no stop notice"
            assert rows(
                "SELECT text FROM messages WHERE role='assistant' ORDER BY rowid"
            ) == [{"text": "answer"}, *([{"text": "w1"}] if wake else [])]
            assert (await main.checkpoint())["block"] is None
        assert not rows("SELECT * FROM main_thread_aborts")

    run_peer(tmp_path, test, StopPeer)


def test_conditional_abort_once_per_attachment(tmp_path):
    """A second stop press while the abort is in flight sends nothing more."""

    async def test(peer, path):
        peer.optional = [ABORT_EXPECTED]
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("live"))
        turn = f"delivery-{item.delivery_id}"
        runner = runner_for(await MainThread.open(), path)
        waiting, checked = asyncio.Event(), asyncio.Event()
        wait, check = runner._wait_for_turn, runner._abort_if_proven

        async def wait_for_turn(*args):
            waiting.set()
            await wait(*args)

        async def abort_if_proven(*args):
            await check(*args)
            checked.set()

        runner._wait_for_turn = wait_for_turn
        runner._abort_if_proven = abort_if_proven
        peer.abort_end = asyncio.Event()
        peer.on_abort = lambda: peer.history.extend(ended_turn(turn, "user_stop"))
        task = asyncio.create_task(runner.run(until_idle()))
        try:
            await within(waiting.wait())
            await within(checked.wait())  # the check at the join: no stop yet
            assert not aborts(peer)
            for _ in range(2):
                checked.clear()
                await within(runner.cancel(item.id, channel="web", expect="running"))
                await within(checked.wait())
                assert aborts(peer) == [
                    {"scope": "foreground", "expected_delivery_id": item.delivery_id}
                ]
            peer.abort_end.set()
            await within(task)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)
        await within(runner_for(await MainThread.open(), path).run(until_idle()))
        await assert_runner_closed(peer, runner)
        assert len(aborts(peer)) == 1, "the reconnect finds the terminal"
        assert (await main.ended(item.id))["reason"] == "user_stop"

    run_peer(tmp_path, test, StopPeer)


def test_fake_peer_refuses_the_condition_unless_negotiated(tmp_path):
    """As zeta does (abort_scope.py:50): the pin tests would block on a leak."""

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("x"))
        await main.claim_next()
        peer.delivered.add(item.delivery_id)
        client = await Client.connect(path)
        try:
            await within(
                client.call(
                    "hello",
                    protocol_version="1.2",
                    features=(*FEATURES, *MAIN_FEATURES),
                )
            )
            with pytest.raises(zeta_client.Rejected) as refused:
                await within(
                    client.call(
                        "abort",
                        scope="foreground",
                        expected_delivery_id=item.delivery_id,
                    )
                )
            assert refused.value.code == -32602
        finally:
            await client.close()

    run_peer(tmp_path, test, StopPeer)


def test_abort_after_terminal_is_a_no_op(tmp_path):
    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("done", channel="imessage"))
        await main.claim_next()
        turn = f"delivery-{item.delivery_id}"
        peer.delivered.add(item.delivery_id)
        peer.history.extend(
            [
                *delivery_rows(turn, item.delivery_id),
                *ended_turn(turn, "completed", "answer"),
            ]
        )
        assert await main.cancel(item.id, channel="web", expect="running")
        runner = runner_for(await MainThread.open(), path)
        await asyncio.wait_for(runner.run(until_idle()), 10)
        await assert_runner_closed(peer, runner)
        assert not aborts(peer)
        assert await main.ended(item.id) == {
            "event_id": item.id,
            "channel": "imessage",
            "reason": "completed",
            "requested_by": None,
        }
        assert outbound() == [
            {"event_id": item.id, "channel": "imessage", "payload": "answer"}
        ]
        assert not rows("SELECT * FROM main_thread_aborts")

    run_peer(tmp_path, test, StopPeer)


def test_abort_reads_frames_queued_after_the_join_first(tmp_path):
    """A terminal queued right after the join ends proof (b) before any abort."""

    async def test(peer, path):
        main = await within(MainThread.open())
        await within(open_root(peer, path, main))
        item = await within(main.enqueue(inbound("ending")))
        await within(main.claim_next())
        turn = f"delivery-{item.delivery_id}"
        peer.delivered.add(item.delivery_id)
        peer.history.extend(delivery_rows(turn, item.delivery_id))
        assert await within(main.cancel(item.id, channel="web", expect="running"))
        peer.hold_turn = True  # the join says running, then agent_end follows
        runner = runner_for(await within(MainThread.open()), path)
        wait = runner._wait_for_turn

        async def wait_for_turn(client, *args):
            async def queued():
                while client.events.empty():
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(queued(), 10)
            peer.history.extend(ended_turn(turn, "completed", "answer"))
            await wait(client, *args)

        runner._wait_for_turn = wait_for_turn
        await asyncio.wait_for(runner.run(until_idle()), 10)
        await within(assert_runner_closed(peer, runner))
        assert not aborts(peer), "the queued terminal ended the proof"
        assert await within(main.ended(item.id)) == {
            "event_id": item.id,
            "channel": "web",
            "reason": "completed",
            "requested_by": None,
        }
        assert (await within(main.checkpoint()))["block"] is None

    run_peer(tmp_path, test, StopPeer)


PAGE = {
    "data": {"kind": "ticket", "id": "NM-1", "title": "fix sync"},
    "label": "NM-1 fix sync",
}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def test_envelope_retry_is_byte_identical_and_oversize_is_never_sent(tmp_path):
    """D4: the host_context comes only from stored columns and fits 16 KiB."""

    async def test(peer, path):
        main = await within(MainThread.open())
        await within(open_root(peer, path, main))
        web = await within(main.enqueue(replace(inbound("page"), context=PAGE)))
        changed = replace(inbound("page"), context={"data": {}, "label": "other"})
        assert await within(main.enqueue(changed)) == web, "the first acceptance wins"
        sms = await within(main.enqueue(inbound("sms", stamp=1, channel="imessage")))
        text_page = replace(inbound("x", stamp=2, channel="imessage"), context=PAGE)
        with pytest.raises(ContextError) as refused:
            await within(main.enqueue(text_page))
        assert refused.value.code == "context_invalid", "page context is web-only"
        admitted = rows("SELECT * FROM main_thread_daily_admission")
        big = {"data": {"body": "x" * 16_384}, "label": "big"}
        with pytest.raises(ContextError) as refused:
            await within(main.enqueue(replace(inbound("big", stamp=2), context=big)))
        assert (refused.value.status, refused.value.code) == (413, "context_too_large")
        assert rows("SELECT * FROM main_thread_daily_admission") == admitted
        assert not rows(
            "SELECT id FROM main_thread_receipts WHERE external_message_id='big'"
        ), "nothing is admitted"
        # A stored envelope that no longer fits fails before send, not in zeta.
        late = await within(main.enqueue(inbound("late", stamp=3)))
        with closing(connect("agent")) as db, db:
            db.execute(
                "UPDATE main_thread_events SET context=? WHERE id=?",
                (canonical(big), late.id),
            )
        peer.fault = ("send", "before")  # the first send never reaches zeta
        await asyncio.wait_for(runner_for(main, path).run(until_idle()), 10)
        assert (await within(main.checkpoint()))["block"] is not None and not peer.sends
        await asyncio.wait_for(runner_for(main, path).run(until_idle()), 10)
        assert peer.sends == [web.delivery_id, sms.delivery_id]
        sent = [p["host_context"] for m, p in peer.calls if m == "send"]
        assert canonical(sent[0]) == canonical(sent[1]), "the retry is byte-identical"
        reply = {"channel": "web", "format": "markdown", "verbosity": "normal"}
        assert sent[1] == {
            "label": "channel event",
            "data": {
                "kind": "channel_event",
                "schema": 1,
                "channel": "web",
                "event_id": web.id,
                "sent_at": "2026-01-01T00:00:00.000000+00:00",
                "reply": reply | {"max_chunk_chars": 0},
                "page_context": PAGE,
            },
        }
        assert sent[2]["data"]["reply"]["channel"] == "imessage"
        assert "page_context" not in sent[2]["data"]
        assert "owner" not in canonical(sent[2]), "no external address"
        assert await within(main.ended(late.id)) == {
            "event_id": late.id,
            "channel": "web",
            "reason": "context_too_large",
            "requested_by": None,
        }

    run_peer(tmp_path, test, MainPeer)


def test_abort_residual_race_cancels_a_wake_and_keeps_routes(tmp_path):
    """The turn ends before zeta handles abort; foreground scope hits a wake."""

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("racing", channel="imessage"))
        await main.claim_next()
        turn = f"delivery-{item.delivery_id}"
        peer.delivered.add(item.delivery_id)
        peer.running_turn = True
        peer.history.extend(delivery_rows(turn, item.delivery_id))
        assert await main.cancel(item.id, channel="web", expect="running")
        cancelled = [r for r in main_wake("w1") if r["role"] != "assistant"]
        cancelled[-1]["data"]["reason"] = "user_stop"
        follow_up = [
            turn_start("w2", ("w1-0",)),
            *ended_turn("w2", "completed", "later"),
        ]
        follow_up[0]["data"]["cause"][0]["kind"] = "task_exited"
        peer.on_abort = lambda: peer.history.extend(
            [*ended_turn(turn, "completed", "answer"), *cancelled, *follow_up]
        )
        for _ in range(2):
            runner = runner_for(await MainThread.open(), path)
            await asyncio.wait_for(runner.run(until_idle()), 10)
            await assert_runner_closed(peer, runner)
            assert aborts(peer) == [{"scope": "foreground"}]
            assert (await main.ended(item.id))["reason"] == "completed"
            assert outbound() == [
                {"event_id": item.id, "channel": "imessage", "payload": "answer"}
            ], "no stop notice and no misrouted wake reply"
            assert [w["event_id"] for w in wake_rows()] == [None, None]
            assert rows(
                "SELECT text FROM messages WHERE role='assistant' ORDER BY rowid"
            ) == [{"text": "answer"}, {"text": "later"}]

    run_peer(tmp_path, test, StopPeer)


@pytest.mark.parametrize("case", ["attach", "deadline", "lock-free"])
def test_enqueue_never_waits_for_a_whole_run(tmp_path, monkeypatch, case):
    """D1: admission uses the attaching controller, or refuses by a deadline."""

    async def test(peer, path):
        await open_root(peer, path, await MainThread.open())
        main = await MainThread.open()  # real admission, not the stub
        runner = runner_for(main, path)
        reached, release, stop = asyncio.Event(), asyncio.Event(), asyncio.Event()
        sent = asyncio.Event()
        peer.on_send = lambda delivery: sent.set()
        call = Client.call

        async def gated(client, method, **params):
            if method == "resume" and case != "lock-free":
                reached.set()
                await asyncio.wait_for(release.wait(), 10)
            return await call(client, method, **params)

        monkeypatch.setattr(Client, "call", gated)
        if case == "deadline":
            monkeypatch.setattr(zeta_client, "ENQUEUE_DEADLINE", 0.2)
        task = asyncio.create_task(runner.run(stop))
        try:
            if case == "lock-free":
                result = await asyncio.wait_for(
                    asyncio.gather(
                        runner.enqueue(inbound("during")), return_exceptions=True
                    ),
                    10,
                )
            else:
                await asyncio.wait_for(reached.wait(), 10)
                admission = asyncio.create_task(runner.enqueue(inbound("during")))
                if case == "attach":
                    await asyncio.sleep(0.05)
                    assert not admission.done(), "waits for the attaching wake"
                    release.set()
                result = await asyncio.wait_for(
                    asyncio.gather(admission, return_exceptions=True), 10
                )
            (receipt,) = result
            if isinstance(receipt, Unavailable):
                assert case != "attach"
                assert receipt.cause == "engine_unavailable"
                assert not rows("SELECT * FROM main_thread_receipts")
            else:
                assert case != "deadline" and receipt.state == "accepted"
                if case == "attach":
                    # One controller: the admission used the bound client.
                    assert [m for m, _ in peer.calls].count("hello") == 1
                # A stop set before the runner handles the wake leaves the
                # event queued for the next run; wait for its send instead.
                await asyncio.wait_for(sent.wait(), 10)
            release.set()
            stop.set()
            await asyncio.wait_for(task, 10)
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)
        assert peer.sends == (
            [] if isinstance(receipt, Unavailable) else [receipt.delivery_id]
        )

    run_peer(tmp_path, test, MainPeer)


def test_cause_staged_mid_turn_registers_on_the_local_wake(tmp_path):
    """D1: no reconnect is needed to register a cause or to route its wake."""

    async def test(peer, path):
        await open_root(peer, path, await MainThread.open())
        main = await MainThread.open()
        runner = runner_for(main, path)
        source = await asyncio.wait_for(
            runner.enqueue(inbound("source", channel="imessage")), 10
        )
        peer.calls.clear()  # that admission used its own short controller
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        try:
            await asyncio.wait_for(peer.sent.wait(), 10)
            work = {"kind": "background_task", "id": "task-0123456789ab"}
            cause = await asyncio.wait_for(
                runner.register_cause(source.id, work=work, context={"data": None}),
                10,
            )
            await asyncio.wait_for(peer.registered.wait(), 10)
            assert [m for m, _ in peer.calls].count("hello") == 1
            turn = f"delivery-{source.delivery_id}"
            peer.history.extend(
                [
                    *ended_turn(turn, "completed", "answer"),
                    *main_wake("done", [{"work": work, "correlation_key": cause}]),
                ]
            )
            peer.running_turn = False
            await peer.push("agent_end")
            stop.set()
            await asyncio.wait_for(task, 10)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)
        assert [w["event_id"] for w in wake_rows()] == [source.id]
        assert [o["payload"] for o in outbound()] == ["answer", "done"]

    run_peer(tmp_path, test, StopPeer)


def test_idle_wait_wakes_on_local_input_and_server_frames(tmp_path):
    """D1: an idle controller stays attached; shutdown orphans nothing."""

    async def test(peer, path):
        await open_root(peer, path, await MainThread.open())
        main = await MainThread.open()
        late = asyncio.Event()

        async def publish(_, kind, view):
            if kind == "message" and view["text"] == "late":
                late.set()

        runner = runner_for(main, path, publish=publish)
        idle, sent = asyncio.Event(), asyncio.Event()
        wait = runner._wait_while_idle

        async def wait_while_idle(*args):
            idle.set()
            return await wait(*args)

        runner._wait_while_idle = wait_while_idle
        peer.on_send = lambda _: sent.set()
        task = asyncio.create_task(runner.run(asyncio.Event()))
        try:
            await asyncio.wait_for(idle.wait(), 10)
            idle.clear()
            receipt = await asyncio.wait_for(runner.enqueue(inbound("woken")), 10)
            await asyncio.wait_for(sent.wait(), 10)
            assert peer.sends == [receipt.delivery_id]
            await asyncio.wait_for(idle.wait(), 10)
            peer.history.extend(main_wake("late"))
            await peer.live_terminal("turn_start")
            await asyncio.wait_for(late.wait(), 10)
            assert [m for m, _ in peer.calls].count("hello") == 1
            assert runner.attached.is_set() and not task.done()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)
        assert not runner.attached.is_set()

    run_peer(tmp_path, test, MainPeer)


def test_hold_delays_the_claim_and_its_timer_rechecks(tmp_path):
    """A7: the runner asks `hold` before each claim and never sends while held."""

    async def test(peer, path):
        await open_root(peer, path, await MainThread.open())
        main = await MainThread.open()
        seen, until = [], []
        sent = asyncio.Event()
        clock = asyncio.get_running_loop().time

        def hold(queued):
            # Hold the first queued event 0.3 s from its first check, however
            # often the runner rechecks in between.
            seen.append([item["preview"] for item in queued])
            until.append(until[0] if until else clock() + 0.3)
            return max(0, until[0] - clock()), False

        runner = runner_for(main, path, hold=hold)
        peer.on_send = lambda _: sent.set()
        task = asyncio.create_task(runner.run(asyncio.Event()))
        try:
            await asyncio.wait_for(runner.attached.wait(), 10)
            receipt = await asyncio.wait_for(runner.enqueue(inbound("held")), 10)
            await asyncio.sleep(0.1)
            assert peer.sends == [] and seen[-1] == ["input held"]
            assert (await main.queue())["queue"][0]["state"] == "queued"
            await asyncio.wait_for(sent.wait(), 10)  # the timer woke the recheck
            assert peer.sends == [receipt.delivery_id]
            assert clock() >= until[0] and seen[-1] == ["input held"]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)

    run_peer(tmp_path, test, MainPeer)


def test_a_held_text_is_sent_with_its_follow_up_as_one_delivery(tmp_path):
    """A7: a follow-up enqueued during the hold ends it and joins the held
    text: one send that shows both texts, and nothing else is sent."""

    async def test(peer, path):
        await open_root(peer, path, await MainThread.open())
        main = await MainThread.open()
        sent = asyncio.Event()

        def hold(queued):
            return (30, True) if len(queued) == 1 else (0, True)

        runner = runner_for(main, path, hold=hold)
        peer.on_send = lambda _: sent.set()
        task = asyncio.create_task(runner.run(asyncio.Event()))
        try:
            await asyncio.wait_for(runner.attached.wait(), 10)
            text = partial(inbound, channel="imessage")
            first = await asyncio.wait_for(runner.enqueue(text("one")), 10)
            await asyncio.sleep(0.1)
            assert peer.sends == []
            second = await asyncio.wait_for(runner.enqueue(text("two", stamp=1)), 10)
            await asyncio.wait_for(sent.wait(), 10)
            await asyncio.sleep(0.1)
            assert peer.sends == [first.delivery_id]
            send = next(p for m, p in peer.calls if m == "send")
            assert send["text"].splitlines() == [
                "[2026-01-01T00:00:00.000000+00:00] input one",
                "[2026-01-01T00:00:01.000000+00:00] input two",
            ]
            assert peer.envelopes[0]["data"]["joined"] == [
                {"event_id": second.id, "sent_at": "2026-01-01T00:00:01.000000+00:00"}
            ]
            assert (await main.queue())["queue"] == []
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("fault", RPC_FAULTS)
def test_main_runner_durable_block_commit(tmp_path, monkeypatch, fault):

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        queued = await main.enqueue(inbound("blocked"))
        peer.z2_features = []
        runner = runner_for(main, path)
        block = main.block
        entered, release = asyncio.Event(), Event()
        loop = asyncio.get_running_loop()

        def clock():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return "original block"

        async def publish(reason):
            if fault == "cancel-before":
                await cancel_here()
            await block(reason)
            if fault == "success-cancel":
                await cancel_here()
            if fault == "after":
                raise sqlite3.OperationalError("block commit result lost")

        if fault == "before":
            with closing(connect("agent")) as db:
                db.execute("""CREATE TRIGGER stop_block BEFORE UPDATE OF block ON main_thread_runner
                          BEGIN SELECT raise(ABORT, 'block write failed'); END""")
        with monkeypatch.context() as patch:
            patch.setattr(main, "block", publish)
            patch.setattr(
                main_thread,
                "now",
                clock if fault == "suspend" else lambda: "original block",
            )
            task = asyncio.create_task(runner.run(until_idle()))
            try:
                if fault == "suspend":
                    await asyncio.wait_for(entered.wait(), 5)
                    task.cancel()
                    await asyncio.sleep(0)
                    assert runner.lock.locked() and not task.done()
                    assert (await main.checkpoint())["block"] is None
                    release.set()
                if fault in ("before", "after"):
                    with pytest.raises(sqlite3.Error):
                        await asyncio.wait_for(task, 5)
                else:
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 5)
            finally:
                release.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)
        committed = fault in ("suspend", "success-cancel", "after")
        assert (await main.checkpoint())["blocked_at"] == (
            "original block" if committed else None
        )
        assert not peer.sends and await main.active() is None
        if fault == "before":
            with closing(connect("agent")) as db:
                db.execute("DROP TRIGGER stop_block")
        main = await MainThread.open()
        runner = runner_for(main, path)
        expected = "original block" if committed else "retried block"
        for stamp in ("retried block", "do not replace"):
            monkeypatch.setattr(main_thread, "now", lambda stamp=stamp: stamp)
            await runner.run(until_idle())
            await assert_runner_closed(peer, runner)
            assert (await main.checkpoint())["blocked_at"] == expected
            assert (await main.checkpoint())["block"] == "protocol_mismatch"
        assert [method for method, _ in peer.calls] == ["hello"] * 3
        peer.z2_features = ["notification_context_v1"]
        await runner.run(until_idle())
        await assert_runner_closed(peer, runner)
        assert peer.sends == [queued.delivery_id]
        assert (await main.checkpoint())["block"] is None

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize(
    "fault", ["cancel-before", "suspend", "success-cancel", "before"]
)
def test_main_runner_shutdown_does_not_orphan_controller(tmp_path, monkeypatch, fault):

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        first = await main.enqueue(inbound("first"))
        waiting = asyncio.Event()
        real_wait_closed = asyncio.StreamWriter.wait_closed
        close_calls = 0

        async def wait_closed(writer):
            nonlocal close_calls
            if writer is peer.writer:
                return await real_wait_closed(writer)
            close_calls += 1
            waiting.set()
            if fault == "cancel-before":
                await cancel_here()
            elif fault == "suspend":
                await asyncio.wait_for(asyncio.Event().wait(), 5)
            elif fault == "before":
                raise OSError("close wait failed")
            await real_wait_closed(writer)
            if fault == "success-cancel":
                await cancel_here()

        runner = runner_for(main, path)
        with monkeypatch.context() as patch:
            patch.setattr(asyncio.StreamWriter, "wait_closed", wait_closed)
            task = asyncio.create_task(runner.run(until_idle()))
            try:
                await asyncio.wait_for(waiting.wait(), 5)
                assert peer.sends == [first.delivery_id]
                if fault == "suspend":
                    # A scheduler wake cancelled before it gets the lock never
                    # acquires a second controller or consumes queued input.
                    pending_wake = asyncio.create_task(runner.run(until_idle()))
                    try:
                        await asyncio.sleep(0)
                        pending_wake.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await asyncio.wait_for(pending_wake, 5)
                    finally:
                        pending_wake.cancel()
                        await asyncio.gather(pending_wake, return_exceptions=True)
                    task.cancel()
                if fault == "before":
                    await asyncio.wait_for(task, 5)
                else:
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 5)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)
        assert close_calls == 1  # No timer/reconnect task is installed by the runner.
        transcript = rows("SELECT * FROM messages ORDER BY rowid")
        main = await MainThread.open()
        runner = runner_for(main, path)
        await runner.run(until_idle())
        await assert_runner_closed(peer, runner)
        assert peer.sends == [first.delivery_id]
        assert rows("SELECT * FROM messages ORDER BY rowid") == transcript

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize(
    "case", ["invalid-text", "cancel-queued", "cancel-dispatching"]
)
def test_main_runner_only_skips_the_unsubmitted_event(tmp_path, monkeypatch, case):
    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        event = inbound("skipped", channel="imessage")
        if case == "invalid-text":
            event = replace(event, text="")
        first = await main.enqueue(event)
        next_event = await main.enqueue(inbound("next", stamp=1))
        if case == "cancel-queued":
            assert await main.cancel(first.id, channel="web", expect="queued")
        if case == "cancel-dispatching":
            call = Client.call

            async def cancel_after_claim(client, method, **params):
                result = await call(client, method, **params)
                if (
                    method == "delivery_status"
                    and params["delivery_id"] == first.delivery_id
                ):
                    assert (await main.active()).state == "dispatching"
                    assert await main.cancel(first.id, channel="web", expect="running")
                return result

            monkeypatch.setattr(Client, "call", cancel_after_claim)
        runner = runner_for(main, path)
        await runner.run(until_idle())
        await assert_runner_closed(peer, runner)
        assert peer.sends == [next_event.delivery_id]
        assert rows("SELECT state FROM main_thread_events ORDER BY seq") == [
            {"state": "failed" if case == "invalid-text" else "cancelled"},
            {"state": "completed"},
        ]
        assert not rows("SELECT * FROM main_thread_aborts")
        assert not await main.next_outbound("imessage")
        assert await main.next_outbound("web") is None

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("kind", ["message", "runner_status"])
@pytest.mark.parametrize("fault", RPC_FAULTS)
def test_main_runner_post_commit_publication(tmp_path, monkeypatch, kind, fault):
    async def test(peer, path):
        main = await MainThread.open()
        first = await main.enqueue(inbound("first", channel="imessage", route="direct"))
        following = await main.enqueue(inbound("following", stamp=1))
        if kind == "runner_status":
            peer.z2_features = []  # Publish a durable block with no provider work.
        sent = {}
        attempted = []
        entered = asyncio.Event()
        failed_id = None

        def target(event, data):
            return event == kind and (
                data.get("role") == "assistant"
                if kind == "message"
                else data.get("block") == "protocol_mismatch"
            )

        def assert_committed(conversation, event, data):
            assert conversation == main.conversation_id
            if event == "message":
                expected = rows(
                    "SELECT id,text,role FROM messages WHERE id=? AND conversation_id=?",
                    (data["id"], conversation),
                )
                assert expected == [
                    {name: data[name] for name in ("id", "text", "role")}
                ]
                if data["role"] == "assistant":
                    out = rows(
                        "SELECT id FROM main_thread_outbound WHERE id=?", (data["id"],)
                    )
                    # D5: only the imessage event's reply has an outbound row.
                    texted = data["text"] == "input first"
                    assert out == ([{"id": data["id"]}] if texted else [])
                    assert rows("SELECT cursor FROM main_thread_runner")[0]["cursor"]
            else:
                assert rows(
                    "SELECT status_id AS id,block,blocked_at,blocked_event FROM main_thread_runner"
                ) == [data]

        async def publish(conversation, event, data):
            nonlocal failed_id
            assert_committed(conversation, event, data)
            identity = (event, data["id"])
            inject = failed_id is None and target(event, data)
            attempted.append(identity)
            if inject:
                failed_id = identity
                if fault == "before":
                    raise OSError("publisher unavailable")
                if fault == "suspend":
                    entered.set()
                    await asyncio.wait_for(asyncio.Event().wait(), 5)
            # Delivery is at least once. The sink upserts by stable view identity.
            assert sent.setdefault(identity, data) == data
            if inject and fault == "success-cancel":
                await cancel_here()
            if inject and fault == "after":
                raise OSError("publication acknowledgement lost")

        runner = runner_for(main, path, publish=publish)
        real_publish = runner._publish_view

        async def cancel_before_publish(event, data):
            nonlocal failed_id
            if target(event, data):
                assert_committed(main.conversation_id, event, data)
                failed_id = (event, data["id"])
                await cancel_here()
            await real_publish(event, data)

        if fault == "cancel-before":
            monkeypatch.setattr(runner, "_publish_view", cancel_before_publish)
        task = asyncio.create_task(runner.run(until_idle()))
        try:
            if fault == "suspend":
                await asyncio.wait_for(entered.wait(), 5)
                task.cancel()
            error = (
                PublicationFailed
                if fault in ("before", "after")
                else asyncio.CancelledError
            )
            with pytest.raises(error):
                await asyncio.wait_for(task, 5)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)
        assert failed_id is not None
        assert (failed_id in sent) == (fault in ("success-cancel", "after"))
        assert (failed_id in attempted) == (fault != "cancel-before")
        if kind == "message":
            assert peer.sends == [first.delivery_id]
            assert (await main.checkpoint())["block"] is None
            out = await main.next_outbound("imessage")
            assert (out.id, out.event_id, out.external_thread) == (
                failed_id[1],
                first.id,
                "direct",
            )
            assert not await main.next_outbound("web")
        else:
            assert not peer.sends
            assert (await main.checkpoint())["status_id"] == failed_id[1]
            assert not rows("SELECT id FROM messages")

        main = await MainThread.open()
        restarted = runner_for(main, path, publish=publish)
        await restarted.run(until_idle())
        await assert_runner_closed(peer, restarted)
        assert failed_id in sent
        assert attempted.count(failed_id) == (1 if fault == "cancel-before" else 2)
        if kind == "runner_status":
            assert not peer.sends
            await restarted.run(
                until_idle()
            )  # Same block: no new event ID or repeated publication.
            await assert_runner_closed(peer, restarted)
            assert attempted.count(failed_id) == (1 if fault == "cancel-before" else 2)
            assert [event for event, _ in sent if event == "runner_status"] == [
                "runner_status"
            ]
            peer.z2_features = ["notification_context_v1"]
            await restarted.run(until_idle())
            await assert_runner_closed(peer, restarted)
        else:
            assert await main.next_outbound("imessage") == out
        assert peer.sends == [first.delivery_id, following.delivery_id]
        assert await main.next_outbound("web") is None
        assert not rows("SELECT * FROM audit_events")
        assert len(rows("SELECT id FROM main_thread_outbound")) == 1
        assert len(rows("SELECT id FROM messages")) == 4
        assert {identity for event, identity in sent if event == "message"} == {
            row["id"] for row in rows("SELECT id FROM messages")
        }
        assert (await main.checkpoint())["block"] is None

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize(
    "boundary",
    [
        "B1-before-request",
        "B2-in-flight",
        "B3-before-reply",
        "B4-before-bind",
        "B5-before-history",
        "B6-before-claim",
    ],
)
def test_restart_safe_create(tmp_path, monkeypatch, boundary):
    class Bindings:
        def __init__(self, generation):
            self.generation = generation

        def begin_main(self, conversation, mutate):
            return {"nm": {"headers": {"X-Test-Attachment": self.generation}}}

        main_scope = None

        def end_main(self):
            pass

    async def test(peer, path):
        main = await MainThread.open()
        operation = (await main.checkpoint())["operation_id"]
        # Read-only entries avoid needing an approval/interactive tool fixture.
        queued = [
            await main.enqueue(inbound(str(i), stamp=i, channel="imessage"))
            for i in range(2)
        ]
        peer.history.extend(main_wake("preexisting"))
        runner = runner_for(main, path, tools=Bindings("old"))
        rpc = {
            "B1-before-request": "cancel-before",
            "B2-in-flight": "suspend",
            "B3-before-reply": "after",
        }
        if boundary in rpc:
            await interrupt_rpc(peer, runner, monkeypatch, "new_session", rpc[boundary])
        elif boundary == "B5-before-history":
            await interrupt_rpc(
                peer,
                runner,
                monkeypatch,
                "session_history_and_subscribe",
                "cancel-before",
            )
        else:
            owner, method = (
                (main, "bind_session")
                if boundary == "B4-before-bind"
                else (runner, "_dispatch_next")
            )

            async def crash(*args):
                if boundary == "B6-before-claim":
                    assert (await main.checkpoint())["phase"] == "subscribed"
                    assert rows("SELECT text FROM messages") == [
                        {"text": "preexisting"}
                    ]
                await cancel_here()

            with monkeypatch.context() as patch:
                patch.setattr(owner, method, crash)
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(runner.run(until_idle()), 5)
            await assert_runner_closed(peer, runner)

        before = await main.checkpoint()
        bound = boundary.startswith(("B5", "B6"))
        assert before["session_id"] == ("root" if bound else None)
        assert before["operation_id"] == operation and not peer.sends
        assert rows("SELECT state FROM main_thread_events") == [{"state": "queued"}] * 2
        main = await MainThread.open()
        restarted = runner_for(main, path, tools=Bindings("current"))
        await asyncio.wait_for(
            asyncio.gather(restarted.run(until_idle()), restarted.run(until_idle())), 10
        )
        assert (await main.checkpoint())["session_id"] == "root"
        assert list(peer.operations) == [operation]
        assert peer.operations[operation] == {
            "operation_id": operation,
            "session_tree_budget": TEST_BUDGET,
            "session_tree_budget_window": TEST_WINDOW,
        }
        assert peer.create_duplicates == (
            [False, True] if boundary.startswith(("B3", "B4")) else [False]
        )
        attachments = [
            (m, p["mcp_bindings"]["nm"]["headers"]["X-Test-Attachment"])
            for m, p in peer.calls
            if m in ("new_session", "resume")
        ]
        assert attachments[-2] == ("resume" if bound else "new_session", "current")
        if not boundary.startswith("B1"):
            assert attachments[0] == ("new_session", "old")
        assert peer.sends == [q.delivery_id for q in queued]
        assert len(rows("SELECT * FROM main_thread_outbound")) == 2
        assert len(rows("SELECT text FROM messages WHERE text='preexisting'")) == 1

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize(
    ("rpc", "reason", "retryable"),
    [
        (-32005, "new_session_operation_conflict", None),
        (-32005, "new_session_operation_collision", None),
        (-32602, "new_session_operation_settings_too_large", None),
        (-32004, "new_session_operation_in_progress", True),
        (-32004, "new_session_operation_in_progress", 1),
    ],
)
def test_create_operation_error(tmp_path, rpc, reason, retryable):
    class ErrorPeer(MainPeer):
        def apply(self, method, params):
            if method == "new_session" and not self.release.is_set():
                data = {"code": reason}
                if retryable is not None:
                    data["retryable"] = retryable
                return {"error": {"code": rpc, "message": "private", "data": data}}
            return super().apply(method, params)

    async def test(peer, path):
        main = await MainThread.open()
        q = await main.enqueue(inbound("queued"))
        runner = runner_for(main, path)
        await runner.run(until_idle())
        checkpoint = await main.checkpoint()
        assert checkpoint["block"] == (
            "engine_rejected" if retryable == 1 and retryable is not True else reason
        )
        assert checkpoint["session_id"] is None and not peer.sends
        if retryable is True:
            peer.release.set()
            await runner.run(until_idle())
            assert peer.sends == [q.delivery_id]
            assert len([p for m, p in peer.calls if m == "new_session"]) == 2
            assert all(
                p["operation_id"] == checkpoint["operation_id"]
                for m, p in peer.calls
                if m == "new_session"
            )

    run_peer(tmp_path, test, ErrorPeer)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("duplicate", None),
        ("duplicate", 0),
        ("attached", True),
        ("attached", "idle"),
        ("session", {"session_id": None}),
    ],
)
def test_create_result_fails_closed(tmp_path, field, value):
    class BadCreate(MainPeer):
        def apply(self, method, params):
            result = super().apply(method, params)
            if method == "new_session":
                result["result"][field] = value
            return result

    async def test(peer, path):
        main = await MainThread.open()
        await main.enqueue(inbound("queued"))
        await runner_for(main, path).run(until_idle())
        checkpoint = await main.checkpoint()
        assert (
            checkpoint["session_id"] is None
            and checkpoint["block"] == "root_attachment_invalid"
        )
        assert not peer.sends

    run_peer(tmp_path, test, BadCreate)


@pytest.mark.parametrize(
    "case",
    [
        "direct-ack",
        "late-registration",
        "receipt-crash",
        "history-crash",
        "project-rollback",
        "history-unavailable",
        "owner-forked",
        "source-forked",
        "unknown-source",
        "wrong-work",
        "inconsistent-owner",
        "ambiguous-work",
        "wrong-session",
        "inconsistent-start",
        "wrong-receipt",
        "live-and-history",
        "live-conflict",
    ],
)
def test_branch_global_notification_association(tmp_path, monkeypatch, case):
    class AssociationPeer(MainPeer):
        def apply(self, method, params):
            if (
                case == "history-unavailable"
                and method == "session_history"
                and not self.release.is_set()
            ):
                return {
                    "error": {
                        "code": -32005,
                        "message": "state unavailable",
                        "data": {"code": "state_unavailable", "retryable": True},
                    }
                }
            return super().apply(method, params)

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        inbound_receipt = await main.enqueue(inbound("source", channel="imessage"))
        await main.cancel(inbound_receipt.id, channel="web", expect="queued")
        work = {"kind": "background_task", "id": "task-0123456789ab"}
        runner = runner_for(main, path)
        source_id = "completion-0"
        notice = main_wake("completion", start=case != "direct-ack")
        if case == "direct-ack":
            # Exact direct ack projection: the marker reprojects the source
            # notification and adds its derived association shadow, not a staged
            # model frame or a matching wake-start row. No live frame is sent.
            notice.pop(1)
        if case in ("live-and-history", "live-conflict"):
            peer.running_turn = True

            async def feed_live():
                while not any(
                    m == "session_history_and_subscribe" for m, _ in peer.calls
                ):
                    await asyncio.sleep(0)
                live_items = [
                    item
                    if case == "live-and-history"
                    else item | {"correlation_key": "bad"}
                ]
                peer.history.extend([*notice, row])
                peer.running_turn = False
                for seq, (name, data) in enumerate(
                    (
                        ("notification_context_associated", {"items": live_items}),
                        ("agent_end", {}),
                    ),
                    1,
                ):
                    await peer.write(
                        peer.writer,
                        {
                            "jsonrpc": "2.0",
                            "method": "event",
                            "params": {
                                "event": name,
                                "data": data,
                                "session_id": "root",
                                "stream_id": f"stream-{peer.streams}",
                                "seq": seq,
                            },
                        },
                    )
        else:
            peer.history.extend(notice)
        if case == "late-registration":
            await runner.run(
                until_idle()
            )  # The wake previously projected transcript-only.
            assert not await main.next_outbound("imessage")
        if case == "inconsistent-start":
            notice[0]["data"]["cause"][0]["kind"] = "agent_completion"
        correlation = await runner.register_cause(
            inbound_receipt.id, work=work, context={"data": None}
        )
        item = {
            "work": work,
            "correlation_key": correlation,
            "source": {"notification_id": source_id},
        }
        peer.terminal_source = (
            "other-notification" if case == "wrong-receipt" else source_id
        )
        if case == "wrong-work":
            item["work"] = {"kind": "background_task", "id": "task-aaaaaaaaaaaa"}
        if case == "unknown-source":
            item["source"] = {"notification_id": "unknown"}
        owner = "ack-owner" if case == "direct-ack" else "late-registration-owner"
        row = association_row(owner, [item])
        if case == "wrong-session":
            row["session_id"] = "another-root"
        if case == "direct-ack":
            peer.history.insert(1, row)
            peer.terminal_source = None  # Register-first direct ack.
        elif case not in ("live-and-history", "live-conflict"):
            peer.history.append(row)
        if case == "ambiguous-work":
            peer.history.extend(main_wake("competing"))
            peer.history.append(
                association_row(
                    "other", [item | {"source": {"notification_id": "competing-0"}}]
                )
            )
            peer.terminal_source = None
        if case == "inconsistent-owner":
            peer.history.append(
                association_row("other", [item | {"correlation_key": "unknown"}])
            )
        if case == "owner-forked":
            peer.history.remove(row)
        if case == "source-forked":
            peer.history.remove(next(r for r in notice if r["id"] == source_id))
        if case in ("receipt-crash", "history-crash"):
            rpc = (
                "session_history_and_subscribe"
                if case == "receipt-crash"
                else "session_history"
            )
            await interrupt_rpc(
                peer,
                runner,
                monkeypatch,
                rpc,
                "cancel-before" if case == "receipt-crash" else "success-cancel",
            )
            assert rows("SELECT state,expected_source FROM main_thread_causes") == [
                {"state": "accepted", "expected_source": source_id}
            ]
            assert not rows("SELECT * FROM main_thread_wakes")
        if case == "project-rollback":
            with closing(connect("agent")) as db:
                db.execute("""CREATE TRIGGER stop_outbound BEFORE INSERT ON main_thread_outbound
                    BEGIN SELECT raise(ABORT, 'outbox write failed'); END""")
            await runner.run(until_idle())
            assert (await main.checkpoint())["block"] == "reconciliation_invalid"
            assert not rows("SELECT * FROM main_thread_wakes")
            assert rows("SELECT owned_source FROM main_thread_causes") == [
                {"owned_source": None}
            ]
            assert (await main.checkpoint())["cursor"] is None
            with closing(connect("agent")) as db:
                db.execute("DROP TRIGGER stop_outbound")
        if case == "history-unavailable":
            await runner.run(until_idle())
            assert (await main.checkpoint())["block"] == "history_state_unavailable"
            assert not rows("SELECT * FROM main_thread_wakes")
            peer.release.set()
        if case in ("live-and-history", "live-conflict"):
            await asyncio.wait_for(
                asyncio.gather(runner.run(until_idle()), feed_live()), 5
            )
        else:
            for _ in range(2):
                main = await MainThread.open()
                await runner_for(main, path).run(until_idle())
        routable = case in {
            "direct-ack",
            "late-registration",
            "receipt-crash",
            "history-crash",
            "project-rollback",
            "history-unavailable",
            "live-and-history",
        }
        wakes = rows("SELECT event_id FROM main_thread_wakes")
        if case == "ambiguous-work":
            assert len(wakes) == 2
            assert all(wake == {"event_id": None} for wake in wakes)
            assert not rows("SELECT * FROM main_thread_outbound")
            return
        assert wakes == [
            {
                "event_id": inbound_receipt.id if routable else None,
            }
        ]
        assert len(rows("SELECT * FROM main_thread_outbound")) == int(routable)
        assert rows("SELECT text FROM messages") == [{"text": "completion"}]
        assert not rows("SELECT * FROM audit_events") and not peer.sends

    run_peer(tmp_path, test, AssociationPeer)


@pytest.mark.parametrize(
    "field",
    [
        "root_session_id",
        "kind",
        "starts_at",
        "ends_at",
        "updated_at",
        "limits",
        "used",
        "remaining",
        "warning_percents",
        "next_warning_percent",
        "in_flight",
        "exhausted",
        "state",
        "alias",
    ],
)
@pytest.mark.parametrize("rpc", ["new_session", "resume", "status"])
def test_window_snapshot_fail_closed(tmp_path, rpc, field):
    values = {
        "root_session_id": "foreign",
        "kind": "cumulative",
        "starts_at": "2026-01-01",
        "ends_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00+01:00",
        "limits": {"tokens": False},
        "used": [],
        "remaining": {},
        "warning_percents": [80],
        "next_warning_percent": True,
        "in_flight": True,
        "exhausted": ["tokens"],
        "state": "warning",
    }

    class BudgetPeer(MainPeer):
        def apply(self, method, params):
            response = super().apply(method, params)
            if method == rpc and self.release.is_set():
                result = response["result"]
                if field == "alias":
                    result["session_tree_budget"] = result.pop(
                        "session_tree_budget_window"
                    )
                else:
                    result["session_tree_budget_window"][field] = values[field]
            return response

    async def test(peer, path):
        main = await MainThread.open()
        if rpc != "new_session":
            await open_root(peer, path, main)
        await main.enqueue(inbound("queued"))
        peer.release.set()
        await runner_for(main, path).run(until_idle())
        assert (await main.checkpoint())["block"] == "budget_window_invalid"
        assert not peer.sends
        assert rows("SELECT state FROM main_thread_events") == [{"state": "queued"}]

    run_peer(tmp_path, test, BudgetPeer)


def budget_event_id(label):
    return hashlib.sha256(label.encode()).hexdigest()


def budget_row(identity, snapshot, transition, **extra):
    return {
        "id": f"budget-{identity}",
        "role": "system",
        "event": "session_tree_budget_window_changed",
        "data": {
            "transition": transition,
            "event_id": budget_event_id(identity),
            "window_id": snapshot["window_id"],
            "session_tree_budget_window": snapshot,
            **extra,
        },
    }


def warning_row(identity, snapshot, percent):
    return budget_row(
        identity,
        snapshot,
        "warning",
        metric="tokens",
        threshold_percent=percent,
        source_session_id="root:1",
        source_kind="background",
    )


@pytest.mark.parametrize("delivery", ["live", "history-only"])
def test_window_warnings_ordered_and_recovered(tmp_path, monkeypatch, delivery):
    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        peer.running_turn = True
        peer.tokens = 4_600_000
        warnings = [
            warning_row(f"threshold-{n}", budget_snapshot(peer.tokens), n)
            for n in (70, 90)
        ]
        views = []

        async def publish(_, kind, view):
            if kind == "usage_warning":
                views.append((view["id"], view["percent"]))

        runner = runner_for(main, path, publish=publish)
        received = asyncio.Event()
        original = runner._wait_for_turn

        async def waiting(*args):
            received.set()
            await original(*args)

        monkeypatch.setattr(runner, "_wait_for_turn", waiting)
        task = asyncio.create_task(runner.run(until_idle()))
        try:
            await asyncio.wait_for(received.wait(), 5)
            peer.history.extend(warnings)
            peer.running_turn = False
            if delivery == "history-only":
                peer.writer.close()
            else:
                # The 70 live frame can be lost; replay must still publish 70 first.
                await peer.write(
                    peer.writer,
                    {
                        "jsonrpc": "2.0",
                        "method": "event",
                        "params": {
                            "session_id": "root",
                            "stream_id": f"stream-{peer.streams}",
                            "seq": 1,
                            "event": warnings[1]["event"],
                            "data": warnings[1]["data"],
                        },
                    },
                )
            await asyncio.wait_for(task, 5)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if delivery == "history-only":
            assert not views
            runner = runner_for(await MainThread.open(), path, publish=publish)
        await runner.run(until_idle())
        await runner.run(until_idle())
        assert views == [
            (budget_event_id("threshold-70"), 70),
            (budget_event_id("threshold-90"), 90),
        ]
        assert len(await main.warnings()) == 2

    run_peer(tmp_path, test, MainPeer)


def test_budget_exhaustion_and_skipped_day_renewal(tmp_path):
    async def test(peer, path):
        main = await MainThread.open()
        event = inbound("queued")
        receipt = await main.enqueue(event)
        runner = runner_for(main, path)
        peer.tokens = 5_000_000
        await runner.run(until_idle())
        assert (await main.checkpoint())["block"] == "tree_budget_exhausted"
        assert rows("SELECT state FROM main_thread_events") == [{"state": "queued"}]
        refused = await runner.enqueue(inbound("blocked"))
        assert refused.reason == "tree_budget_exhausted"
        assert await runner.enqueue(event) == receipt
        peer.day, peer.tokens = "2026-01-04", 0
        peer.history.extend(
            [
                budget_row(
                    "renewed",
                    budget_snapshot(day=peer.day),
                    "renewal",
                    previous_window_id="2026-01-01",
                    skipped_windows=2,
                ),
                warning_row(
                    "late-90",
                    budget_snapshot(5_100_000) | {"updated_at": "2026-01-04T00:00:00Z"},
                    90,
                ),
            ]
        )
        assert (await runner.enqueue(inbound("next"))).state == "accepted"
        await runner.run(until_idle())
        checkpoint = await main.checkpoint()
        assert (
            checkpoint["block"] is None
            and json.loads(checkpoint["budget_window"])["window_id"] == peer.day
        )
        assert len(peer.sends) == 2 and peer.sends[0] == receipt.delivery_id
        # A late warning of a past window is stored but never republished.
        assert rows("SELECT id FROM main_thread_warnings") == [
            {"id": budget_event_id("late-90")}
        ]
        assert await main.warnings() == []

    run_peer(tmp_path, test, MainPeer)


def test_resume_budget_policy_conflict_keeps_root_and_queue(tmp_path):
    class ConflictPeer(MainPeer):
        def apply(self, method, params):
            if method == "resume":
                assert params["session_tree_budget_window"] == TEST_WINDOW
                return {
                    "error": {
                        "code": -32005,
                        "data": {
                            "code": "session_tree_budget_window_conflict",
                            "session_tree_budget": TEST_BUDGET,
                            "session_tree_budget_window": None,
                        },
                    }
                }
            return super().apply(method, params)

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        await main.enqueue(inbound("queued"))
        await runner_for(main, path).run(until_idle())
        checkpoint = await main.checkpoint()
        assert checkpoint["session_id"] == "root"
        assert checkpoint["block"] == "session_tree_budget_window_conflict"
        assert not peer.sends and not any(m == "new_session" for m, _ in peer.calls)

    run_peer(tmp_path, test, ConflictPeer)


@pytest.mark.parametrize("malformed", [False, True])
def test_live_budget_refusal_blocks_queued_work(tmp_path, monkeypatch, malformed):
    async def test(peer, path):
        main = await MainThread.open()
        await main.enqueue(inbound("waiting"))
        runner = runner_for(main, path)
        peer.running_turn = True
        wait = runner._wait_for_turn

        async def inject(client, session, stream, old_stream, active):
            snapshot = budget_snapshot(
                5_000_000, session="other" if malformed else "root"
            )
            await peer.write(
                peer.writer,
                {
                    "jsonrpc": "2.0",
                    "method": "event",
                    "params": {
                        "session_id": "root",
                        "stream_id": stream,
                        "seq": 1,
                        "event": "error",
                        "error": {"code": "session_tree_budget_exhausted"},
                        "data": {"session_tree_budget_window": snapshot},
                    },
                },
            )
            await wait(client, session, stream, old_stream, active)

        monkeypatch.setattr(runner, "_wait_for_turn", inject)
        await asyncio.wait_for(runner.run(until_idle()), 5)
        assert (await main.checkpoint())["block"] == (
            "budget_window_invalid" if malformed else "tree_budget_exhausted"
        )
        assert rows("SELECT state FROM main_thread_events") == [{"state": "queued"}]
        assert not peer.sends and not rows("SELECT * FROM main_thread_outbound")

    run_peer(tmp_path, test, MainPeer)


def test_bound_ingress_cap_and_duplicate_receipt(tmp_path):
    async def test(peer, path):
        main = await MainThread.open()
        runner = runner_for(main, path)
        await runner.run(until_idle())

        # Use the real runner preflight for the boundary and duplicate retry.
        async def observe(_):
            return budget_snapshot()

        for i in range(199):
            await main.enqueue(inbound(str(i)), observe=observe)
        event = inbound("200")
        last = await runner.enqueue(event)
        assert last.state == "accepted"
        count = len(peer.calls)
        assert await runner.enqueue(event) == last and len(peer.calls) == count
        assert (await runner.enqueue(inbound("201"))).reason == "daily_event_limit"
        assert rows("SELECT accepted_events FROM main_thread_daily_admission") == [
            {"accepted_events": 200}
        ]

    run_peer(tmp_path, test, MainPeer)


def test_live_reply_view_is_increments_and_skips_nested_tools(tmp_path):
    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        views = []

        async def publish(_, kind, view):
            views.append((kind, view))

        runner = runner_for(main, path, publish=publish)
        # Past the old 64,000-character running total, one delta at the bound.
        deltas = [f"{i:03}" * 1_000 for i in range(30)] + ["x" * DELTA_CHARS]
        for delta in deltas:
            frame = {"event": "assistant_delta", "kind": "assistant", "delta": delta}
            await within(runner._publish_live("root", "stream-1", frame))
        call = {"id": "c1", "name": "bash", "arguments": {}}
        for nested in ({"code_parent_id": "code-1"}, {"agent_instance_id": "root:1"}):
            frame = {"event": "tool_start", "tool_call": call} | nested
            await within(runner._publish_live("root", "stream-1", frame))
        await within(
            runner._publish_live(
                "root", "stream-1", {"event": "tool_start", "tool_call": call}
            )
        )
        increments = [view for kind, view in views if kind == "delta"]
        assert [view["text"] for view in increments] == deltas, (
            "one increment per delta, never the running total"
        )
        assert "".join(view["text"] for view in increments) == "".join(deltas)
        assert max(len(view["text"]) for view in increments) <= DELTA_CHARS
        assert {view["message_key"] for view in increments} == {
            key("main-delta", "root", "stream-1")
        }
        tools = [view["tool"] for kind, view in views if kind == "tool"]
        assert [(t["call_id"], t["name"], t["status"]) for t in tools] == [
            (key("main-tool", "root", "c1"), "bash", "running")
        ], "nested code-mode and child tool frames publish no card"
        views.clear()
        long = "ab" * (DELTA_CHARS // 2) + "z"  # DELTA_CHARS + 1
        frame = {"event": "assistant_delta", "kind": "assistant", "delta": long}
        await within(runner._publish_live("root", "stream-1", frame))
        split = [view["text"] for kind, view in views if kind == "delta"]
        assert len(split) == 2 and "".join(split) == long, "one bound, then the rest"

    run_peer(tmp_path, test, MainPeer)


def turn_start(turn, sources=("n-1",)):
    cause = [{"kind": "task_exited", "notification_id": s} for s in sources]
    return {
        "id": f"start-{turn}",
        "role": "system",
        "event": "turn_start",
        "data": {"turn": 1, "turn_id": turn, "cause": cause},
    }


def card(id):
    return {"id": id, "role": "system", "notification": {"kind": "task_exited"}}


def tool_use(call, name="bash", arguments=None, truncated=False):
    call = {
        "id": call,
        "name": name,
        "arguments": arguments or {},
        "arguments_truncated": truncated,
    }
    return {
        "id": f"use-{call['id']}",
        "role": "assistant",
        "content": [{"type": "tool_use", "tool_call": call}],
        "tool_result": None,
    }


def tool_result(call, *, is_error=False, blocks=(), content="output", **extra):
    result = {
        "tool_call_id": call,
        "content": content,
        "is_error": is_error,
        "content_blocks": list(blocks),
        "structured_content": None,
        **extra,
    }
    return {
        "id": f"result-{call}",
        "role": "tool_result",
        "content": [],
        "tool_result": result,
    }


def thinking(text):
    """A history thinking part as zeta projects it (no signature)."""
    return {"type": "thinking", "text": text, "body": text}


# Values a provider attaches to reasoning that must never be stored or sent.
SECRET_MARKS = (
    "SIGNATURE-not-for-storage",
    "REDACTED-THINKING-not-for-storage",
    "ENCRYPTED-not-for-storage",
)


def dump_database():
    """Every value of every table, for a search that must find nothing."""
    with closing(connect("agent")) as db:
        tables = [
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ]
        return repr(
            [[tuple(row) for row in db.execute(f'SELECT * FROM "{t}"')] for t in tables]
        )


def bash_out(code, stdout, stderr=""):
    return {
        "exit_code": code,
        "stdout": stdout,
        "stderr": stderr,
        "stdout_truncated": False,
        "stderr_truncated": False,
        "cwd_after": "/w",
    }


def approval_carrier(call_id):
    """A call and the synthetic row that re-carried it for an approval."""
    use = tool_use(call_id, "nm__nm_query", {"resource": "tickets.list"})
    carrier = f"carrier-{call_id}"
    frame = {"request_id": call_id, "tool_call": use["content"][0]["tool_call"]}
    return [
        use,
        use | {"id": carrier},
        {"id": carrier, "role": "system", "event": "approval_request", **frame},
    ]


def pretty(arguments):
    return json.dumps(arguments, ensure_ascii=False, indent=2)


IMAGE_STUB = {"type": "image", "mimeType": "image/png", "size": 9, "data_omitted": True}


def steer(delivery, status="delivered"):
    """A steer as zeta writes it: a delivered one is its tagged input row,
    then its terminal row; a dropped one is only the terminal row."""
    text = [{"type": "text", "text": "also check the tests"}]
    end = {
        "id": f"steer-{delivery}",
        "role": "system",
        "event": "delivery_status",
        "delivery_id": delivery,
        "method": "steer",
        "status": status,
        "content": text,
    }
    if status == "dropped":
        return [end | {"reason": "turn_end"}]
    return [
        {
            "id": f"in-{delivery}",
            "role": "user",
            "delivery_id": delivery,
            "content": text,
        },
        end,
    ]


# Shapes zeta 2ba8680 can write around one delivery: `pre` rows are history
# before the shaped send, `before` and `inside` sit in its segment around the
# input, and `invalid` marks shapes zeta cannot produce. A preempted or crashed
# wake leaves a turn_start with no served_turn_end of its own.
OWNERSHIP = {
    "delivery": {},
    "delivery+card": {"inside": [card("n-1")]},
    "delivery+system-staged": {
        "inside": [
            {
                "id": "staged",
                "role": "system",
                "content": [{"type": "text", "text": "[zeta] staged context"}],
            }
        ]
    },
    "delivery+user-without-delivery": {
        "inside": [{"id": "unowned", "role": "user", "content": []}]
    },
    "wake-with-start": {"pre": main_wake("w"), "wakes": ["w"]},
    "wake-direct-ack": {"pre": main_wake("w", start=False), "wakes": ["w"]},
    "orphan-then-delivery": {"before": [turn_start("orphan"), card("n-1")]},
    "orphan-then-wake": {
        "pre": [turn_start("orphan"), *main_wake("w")],
        "wakes": ["w"],
    },
    "orphan-then-correlated-wake": {"correlated": True, "wakes": ["w"]},
    # The crashed wake's partial reply is not the delivery's reply.
    "crash-tail-then-restart": {
        "pre": [turn_start("orphan"), main_reply("orphan", "abandoned")]
    },
    # A hard crash writes no served_turn_end for the delivery. Zeta commits a
    # terminal before it reports idle, so an idle unterminated delivery, or a
    # later opener after its input, proves the crash. A wake's turn id is its
    # turn_start row, so an own-id start after the input is this crash shape.
    "crash-idle-tail": {"crash": True, "reply": False},
    "crash-imessage-partial": {"crash": True},
    # A row zeta appends after the interruption, before the next input,
    # must not hide the next delivery from the replay cursor.
    "crash-then-next-delivery": {
        "crash": True,
        "channel": "web",
        "between": [{"id": "later-notice", "role": "system", "content": []}],
    },
    # History from before approvals were removed: zeta wrote each delivery's
    # policy acceptance right before its input.
    "legacy-policy-acceptance": {
        "before": lambda turn: [
            {
                "id": f"{turn}:policy",
                "role": "system",
                "event": "delivery_tool_policy_changed",
                "data": {
                    "tools": "restricted",
                    "tool_count": 2,
                    "approval_mode": "deny",
                    "revision": 1,
                },
            }
        ]
    },
    "crash-then-wake-open": {"crash": True, "after": main_wake("w")[:-1]},
    "crash-then-wake-closed": {
        "crash": True,
        "after": main_wake("w"),
        "wakes": ["w"],
    },
    # The open tail cannot know the input's future turn id, so only the
    # terminal proves this one malformed.
    "own-start-before-delivery": {
        "before": lambda turn: [turn_start(turn)],
        "invalid": "replay",
    },
    "two-deliveries": {
        "inside": [{"id": "other", "role": "user", "delivery_id": "other"}],
        "invalid": True,
    },
    # session_history_fidelity rows (zeta 6074db7 docs/serve-protocol.md:2007,
    # :4322). A steer is input to the turn it lands in, never an opener.
    "delivery+steer": {"inside": [*steer("steer-1"), *steer("steer-2", "dropped")]},
    # A steer the turn did not read starts a successor turn with no send: it
    # has no owner, so its reply stays in the transcript only.
    "steer-successor-turn": {
        "pre": [*steer("steer-0"), main_reply("s", "steered"), main_end("s")],
        "wakes": ["s"],
    },
    "delivery+tool-rows": {
        "inside": [
            tool_use("c1"),
            tool_result("c1"),
            tool_use("c2", "nm__nm_query"),
            tool_result("c2", is_error=True),
            tool_use("c3"),  # no result before the terminal
        ],
        "tools": [("bash", "done"), ("nm__nm_query", "error"), ("bash", "error")],
    },
    # NM-254 S1: each step keeps its redacted arguments and result line; the
    # text turn still sends only its reply (see the outbound assertion).
    "delivery+steps": {
        "inside": [
            tool_use("c1", arguments={"command": "ls -la\necho hi", "timeout": 9}),
            tool_result("c1", structured_content=bash_out(0, "\n  file-a\nfile-b")),
            tool_use("c2", arguments={"command": "false"}),
            tool_result(
                "c2",
                is_error=True,
                structured_content=bash_out(1, "", "boom: token=fake-secret\nmore"),
            ),
            tool_use("c3", "read", {"path": "/w/a.txt", "offset": 1}),
            tool_result("c3", content="line one\nline two"),
            tool_use(
                "c4",
                "nm__nm_query",
                {
                    "resource": "tickets.list",
                    "params": {"status": "open", "note": "call:\n+14165550199"},
                },
            ),
            tool_result(
                "c4", content='{"phone":"+15555550100","body":"owner:\\n+14165550196"}'
            ),
            tool_use("c5", "read", {"path": "/w/p.png"}),
            tool_result("c5", content="", blocks=[IMAGE_STUB]),
            tool_use("c6", arguments={"command": "sleep 99"}),
            tool_result(
                "c6",
                is_error=True,
                is_canceled=True,
                content="tool execution canceled",
            ),
            tool_use("c7", "write", {"path": "/w/big", "content": "a"}, True),
            tool_result("c7", content="wrote"),
            *approval_carrier("c8"),
            tool_result("c8", content="carried"),
            {
                "id": "use-gone",
                "role": "system",
                "content": [
                    {"type": "text", "text": "[history group too large; truncated]"}
                ],
                "tool_result": None,
            },
            tool_result("gone"),
        ],
        "tools": [
            ("bash", "done"),
            ("bash", "error"),
            ("read", "done"),
            ("nm__nm_query", "done"),
            ("read", "done"),
            ("bash", "canceled"),
            ("write", "done"),
            ("nm__nm_query", "done"),
        ],
        "steps": [
            ("ls -la⏎echo hi", "file-a", 0),
            ("false", "boom: token=[redacted]", 1),
            ("/w/a.txt", "line one", None),
            (
                (
                    'resource="tickets.list", '
                    'params={"status":"open","note":"call:\\n[phone]"}'
                ),
                '{"phone":"[phone]","body":"owner:\\n[phone]"}',
                None,
            ),
            ("/w/p.png", "", None),
            ("sleep 99", "tool execution canceled", None),
            ("/w/big", "wrote", None),
            ('resource="tickets.list"', "carried", None),
        ],
        # The stored detail keeps every argument; a lone subject stays bare.
        "details": [
            pretty({"command": "ls -la\necho hi", "timeout": 9}),
            "false",
            pretty({"path": "/w/a.txt", "offset": 1}),
            pretty(
                {
                    "resource": "tickets.list",
                    "params": {"status": "open", "note": "call:\n[phone]"},
                }
            ),
            "/w/p.png",
            "sleep 99",
            pretty({"path": "/w/big", "content": "a"}),
            pretty({"resource": "tickets.list"}),
        ],
    },
    # NM-254 S4: a Claude-shaped part (thinking, then the call it led to) and
    # a Codex-shaped one (a summary body, an empty text part). Only nonblank
    # thinking text becomes a row; no signature, encrypted content, or
    # redacted thinking data is stored, and the text turn still sends only
    # its reply (see the outbound assertion).
    "delivery+reasoning": {
        "inside": [
            {
                "id": "think-claude",
                "role": "assistant",
                "content": [
                    thinking("I should list the files.\ntoken=abc123 first.")
                    | {"signature": SECRET_MARKS[0]},
                    {"type": "redacted_thinking", "data": SECRET_MARKS[1]},
                    {"type": "thinking", "text": "", "signature": SECRET_MARKS[0]},
                    tool_use("c1", arguments={"command": "ls"})["content"][0],
                ],
            },
            tool_result("c1"),
            {
                "id": "think-codex",
                "role": "assistant",
                "content": [
                    thinking("**Listing files**\n\nCall +14165550199 later.")
                    | {"encrypted_content": SECRET_MARKS[2]},
                    thinking(" \n "),
                    {"type": "text", "text": ""},
                ],
            },
        ],
        "tools": [("bash", "done")],
        "reasoning": [
            ("I should list the files.\ntoken=[redacted] first.", 0),
            ("**Listing files**\n\nCall [phone] later.", 1),
        ],
        "order": ["reasoning", "tool", "reasoning", "assistant", "assistant"],
    },
    "delivery+reasoning-bounded": {
        "inside": [
            row
            for i in range(MAX_STEP_ROWS // 2 + 10)
            for row in (
                {
                    "id": f"think-{i}",
                    "role": "assistant",
                    "content": [
                        thinking(f"step {i}"),
                        tool_use(f"c{i}")["content"][0],
                    ],
                },
                tool_result(f"c{i}"),
            )
        ],
        "tools": [("bash", "done")] * (MAX_STEP_ROWS // 2),
        "reasoning": [(f"step {i}", i) for i in range(MAX_STEP_ROWS // 2)],
    },
    "delivery+image-stub": {
        "inside": [tool_use("c1", "read"), tool_result("c1", blocks=[IMAGE_STUB])],
        "tools": [("read", "done")],
    },
    "delivery+tools-bounded": {
        "inside": [
            row
            for i in range(MAX_STEP_ROWS + 44)
            for row in (tool_use(f"c{i}"), tool_result(f"c{i}"))
        ],
        "tools": [("bash", "done")] * MAX_STEP_ROWS,
    },
    # Malformed fidelity rows fail closed: no partial projection.
    "tool-call-without-name": {
        "inside": [
            {
                "id": "use-x",
                "role": "assistant",
                "content": [{"type": "tool_use", "tool_call": {"id": "x"}}],
            }
        ],
        "invalid": True,
    },
    "tool-result-without-call": {"inside": [tool_result("ghost")], "invalid": True},
    # zeta 6074db7 history_projection.py:280-298: a group too large for one
    # frame becomes one marker row; its tool_use parts are gone, the
    # tool-result rows stay. A documented shape: no block, no card.
    "truncated-group+orphan-result": {
        "inside": [
            {
                "id": "use-c1",
                "role": "system",
                "content": [
                    {"type": "text", "text": "[history group too large; truncated]"}
                ],
                "tool_result": None,
            },
            tool_result("c1"),
        ],
    },
    # The marker must come before the orphan result in its part.
    "orphan-result+later-truncated-group": {
        "inside": [
            tool_result("c1"),
            {
                "id": "use-c2",
                "role": "system",
                "content": [
                    {"type": "text", "text": "[history group too large; truncated]"}
                ],
                "tool_result": None,
            },
        ],
        "invalid": True,
    },
    "image-stub-with-data": {
        "inside": [
            tool_use("c1"),
            tool_result("c1", blocks=[IMAGE_STUB | {"data": "AAAA"}]),
        ],
        "invalid": True,
    },
    "steer-row-malformed": {
        "inside": [{**steer("steer-1", "dropped")[0], "method": "send"}],
        "invalid": True,
    },
}


class OwnershipPeer(MainPeer):
    """Writes one table shape around the first send; later sends are plain."""

    def __init__(self):
        super().__init__()
        self.shape = {}

    def apply(self, method, params):
        result = super().apply(method, params)
        if method == "send" and len(self.sends) == 2:
            self.history[-3:-3] = self.shape.get("between", [])
        if method == "send" and len(self.sends) == 1:
            user, reply, end = self.history[-3:]
            turn = end["data"]["turn_id"]
            before, inside = (
                value(turn) if callable(value) else value
                for value in (
                    self.shape.get("before", []),
                    self.shape.get("inside", []),
                )
            )
            replies = [reply] if self.shape.get("reply", True) else []
            segment = [*before, user, *inside, *replies]
            if self.shape.get("crash"):
                self.history[-3:] = [*segment, *self.shape.get("after", [])]
            else:
                self.history[-3:] = [*segment, end]
        return result


@pytest.mark.parametrize("shape", OWNERSHIP)
def test_turn_ownership_table(tmp_path, shape):
    row = OWNERSHIP[shape]
    invalid = row.get("invalid") in (True, "replay")

    def wakes():
        return rows("SELECT id,event_id FROM main_thread_wakes ORDER BY rowid")

    source = None

    def expected_wakes():
        return [
            {
                "id": key("main-wake", "root", w),
                "event_id": source.id if source else None,
            }
            for w in row.get("wakes", [])
        ]

    async def seed(peer, path, main):
        # Only the later wake that consumes a source may route it; the
        # abandoned wake before it is no evidence either way.
        nonlocal source
        await open_root(peer, path, main)
        peer.shape = row
        pre = row.get("pre", [])
        if row.get("correlated"):
            source = await main.enqueue(inbound("source", channel="imessage"))
            await main.cancel(source.id, channel="web", expect="queued")
            work = {"kind": "child_run", "id": "root:1"}
            cause = await runner_for(main, path).register_cause(
                source.id, work=work, context={"data": None}
            )
            items = [{"work": work, "correlation_key": cause}]
            pre = [turn_start("orphan"), *main_wake("w", items)]
        peer.history.extend(pre)
        if not source:
            return [], []
        return (
            [{"id": source.id, "state": "cancelled"}],
            [{"event_id": source.id, "channel": "imessage", "payload": "w"}],
        )

    crash = row.get("crash", False)
    notice = "interrupted; please send it again"

    def interrupted():
        return rows(
            """SELECT e.state,t.reason FROM main_thread_events e
            JOIN main_thread_terminals t ON t.event_id=e.id ORDER BY e.seq"""
        )

    def transcript():
        return [
            r["text"]
            for r in rows(
                "SELECT text FROM messages WHERE role='assistant' ORDER BY rowid"
            )
        ]

    def tool_cards():
        cards = rows(
            """SELECT m.tool,d.detail FROM messages m
            LEFT JOIN message_detail d ON d.message_id=m.id
            WHERE m.role='tool' ORDER BY m.rowid"""
        )
        assert all(step["detail"] for step in cards), "every step has its detail"
        return [
            (
                tool["name"],
                tool["status"],
                tool["args"],
                tool["result"],
                tool["exit_code"],
                json.loads(detail)["args"]["text"],
            )
            for tool, detail in (
                (json.loads(step["tool"]), step["detail"]) for step in cards
            )
        ]

    def reasoning_rows():
        return [
            (r["text"], r["tool"], json.loads(r["detail"]), r["id"])
            for r in rows(
                """SELECT m.id,m.text,m.tool,d.detail FROM messages m
                JOIN message_detail d ON d.message_id=m.id
                WHERE m.role='reasoning' ORDER BY m.rowid"""
            )
        ]

    def order():
        return [
            r["role"]
            for r in rows("SELECT role FROM messages WHERE role!='user' ORDER BY rowid")
        ]

    async def replay(peer, path, main):
        await asyncio.wait_for(
            runner_for(await MainThread.open(), path).run(until_idle()), 10
        )
        return (
            rows("SELECT id,state FROM main_thread_events ORDER BY seq"),
            rows(
                "SELECT event_id,channel,payload FROM main_thread_outbound ORDER BY seq"
            ),
            wakes(),
            {k: (await main.checkpoint())[k] for k in ("block", "cursor")},
            list(peer.sends),
            interrupted(),
            transcript(),
            tool_cards(),
            reasoning_rows(),
            order(),
        )

    async def check_replay(peer, path):
        main = await MainThread.open()
        prior_events, prior_out = await seed(peer, path, main)
        channel = row.get("channel", "imessage")
        shaped = await main.enqueue(inbound("shaped", channel=channel))
        later = await main.enqueue(inbound("later", stamp=1))
        first = await replay(peer, path, main)
        events, outbound, wake_rows, checkpoint, sends, terminals, text, tools = first[
            :8
        ]
        thoughts, roles = first[8:]
        assert [tool[:2] for tool in tools] == (
            [] if invalid else row.get("tools", [])
        ), "bounded tool cards in history order; none from a malformed segment"
        if "steps" in row:
            assert [tool[2:5] for tool in tools] == row["steps"], "redacted step lines"
        if "details" in row:
            assert [tool[5] for tool in tools] == row["details"], "stored step details"
        turn = f"delivery-{shaped.delivery_id}"
        assert [
            (text, json.loads(fields), detail, id)
            for text, fields, detail, id in thoughts
        ] == [
            (
                text,
                {"provider_summary": True, "clipped": False},
                {"text": text, "provider_summary": True},
                reasoning_id("root", turn, ordinal),
            )
            for text, ordinal in ([] if invalid else row.get("reasoning", []))
        ], "redacted reasoning rows keyed by turn and ordinal"
        if "order" in row:
            assert roles == row["order"], "reasoning before the call it led to"
        if "reasoning" in row:
            stored = dump_database()
            assert not [mark for mark in SECRET_MARKS if mark in stored]
        assert checkpoint["block"] == ("reconciliation_invalid" if invalid else None), (
            "only an impossible shape blocks the queue"
        )
        assert wake_rows == expected_wakes(), "wake rows"
        if invalid:
            assert events == [
                *prior_events,
                {"id": shaped.id, "state": "running"},
                {"id": later.id, "state": "queued"},
            ]
            assert outbound == prior_out and sends == [shaped.delivery_id]
        else:
            assert events == [
                *prior_events,
                {"id": shaped.id, "state": "failed" if crash else "completed"},
                {"id": later.id, "state": "completed"},
            ]
            partial = row.get("reply", True)
            if channel == "web":
                shaped_out = []  # D5: the web transcript is the web delivery.
            elif crash:
                # Partial text of an interrupted text turn is never texted.
                shaped_out = [notice]
            else:
                shaped_out = ["input shaped"] if partial else []
            assert outbound == [
                *prior_out,
                *(
                    {"event_id": shaped.id, "channel": channel, "payload": payload}
                    for payload in shaped_out
                ),
            ], "each delivery's reply goes to its own channel, web to none"
            assert sends == [shaped.delivery_id, later.delivery_id]
            if crash:
                assert terminals[-2] == {"state": "failed", "reason": "interrupted"}
                assert ("input shaped" in text) == partial, "partial reply kept"
        assert not rows("SELECT * FROM audit_events")
        # A restart, and the same input again, replays to the identical state.
        assert await replay(peer, path, main) == first
        assert (await main.enqueue(inbound("shaped", channel=channel))).id == shaped.id
        assert await replay(peer, path, main) == first

    run_peer(tmp_path, check_replay, OwnershipPeer)


def live_tool(event, call_id, arguments, result=None):
    call = {"id": call_id, "name": "bash", "arguments": arguments}
    frame = {"event": event, "tool_call": call}
    return frame | ({"tool_result": result} if event == "tool_end" else {})


START = "2026-12-18T10:00:00.000000+00:00"
TIMED = {"started_at": START, "ended_at": "2026-12-18T10:00:01.250000+00:00"}


def test_live_tool_frames_carry_row_fields_and_zeta_timing(tmp_path):
    """tool_start then tool_end publish the committed row's redacted fields
    and zeta's timing (tool_timing_v1); a restart between the start and the
    commit keeps it, because the row takes it from history."""

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        views = []

        async def publish(_, kind, view):
            views.append((kind, view))

        runner = runner_for(main, path, publish=publish)
        arguments = {"command": "curl -s ?token=abc123 tel:212-555-0123"}
        ended = tool_result("c1", structured_content=bash_out(0, "hi\n"), **TIMED)
        result = ended["tool_result"]
        started = live_tool("tool_start", "c1", arguments) | {"started_at": START}
        for frame in (
            started,
            started | {"code_parent_id": "code-1"},
            live_tool("tool_end", "c1", arguments, result)
            | {"agent_instance_id": "root:1"},
            live_tool("tool_end", "c1", arguments, result),
        ):
            await within(runner._publish_live("root", "stream-1", frame))
        start, end = [view["tool"] for kind, view in views if kind == "tool"]
        line = "curl -s ?token=[redacted] tel:[phone]"
        assert start["status"] == "running" and start["args"] == line
        assert (start["result"], start["started_at"]) == (None, START)
        assert start["duration_ms"] is None
        assert end["status"] == "done" and end["args"] == line
        assert (end["result"], end["exit_code"]) == ("hi", 0)
        assert (end["started_at"], end["duration_ms"]) == (START, 1250)

        peer.history.extend(
            [
                *main_wake("w1")[:-2],
                tool_use("c1", arguments=arguments),
                ended,
                *main_wake("w1")[-2:],
            ]
        )
        await runner.run(until_idle())
        stored = json.loads(
            rows("SELECT tool FROM messages WHERE role='tool'")[0]["tool"]
        )
        assert {k: stored[k] for k in end} == end, "the row keeps the live fields"
        assert runner.steps.detail(end["call_id"]) is None, "cleared on commit"

        # A restart between the start and the commit: zeta's timing still.
        await within(
            runner._publish_live(
                "root",
                "stream-1",
                live_tool("tool_start", "c2", {}) | {"started_at": START},
            )
        )
        restarted = runner_for(main, path)
        peer.history.extend(
            [
                *main_wake("w2")[:-2],
                tool_use("c2"),
                tool_result("c2", **TIMED),
                tool_use("c3"),
                tool_result("c3"),  # before the home advanced, or denied
                *main_wake("w2")[-2:],
            ]
        )
        await restarted.run(until_idle())
        second, third = [
            json.loads(row["tool"])
            for row in rows(
                "SELECT tool FROM messages WHERE role='tool' ORDER BY rowid"
            )[1:]
        ]
        assert (second["started_at"], second["duration_ms"]) == (START, 1250)
        assert (third["started_at"], third["duration_ms"]) == (None, None)

    run_peer(tmp_path, test, MainPeer)


def live_frames(frames):
    """Wire-shaped live frames of one top-level turn."""
    shaped = []
    for frame in frames:
        if isinstance(frame, str):  # a thinking delta
            frame = {"event": "assistant_delta", "kind": "thinking", "delta": frame}
        shaped.append(frame)
    return shaped


def reasoning_text(views, id):
    """A block's text as the web builds it from its frames."""
    text = ""
    for view in views:
        if view["id"] == id:
            text = view["text"] if view["replace"] else text + view["text"]
    return text


def test_live_reasoning_takes_its_committed_row_id(tmp_path, monkeypatch):
    """Each run of thinking deltas is one block keyed by the turn and its
    ordinal: the committed row has the same id and text, so the web swaps it
    in place. Text is redacted whole and a word is sent only once complete;
    no signature reaches a frame or the database."""
    monkeypatch.setenv("NM_AGENT_PROVIDER", "claude")

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        views = []

        async def publish(_, kind, view):
            views.append((kind, view))

        runner = runner_for(main, path, publish=publish)
        first = "Check the files first: token=abc123 and +14165550199 then run ls."
        call = {"id": "c1", "name": "bash", "arguments": {"command": "ls"}}
        start = {"event": "turn_start", "data": {"turn": 1, "turn_id": "w1"}}
        frames = live_frames(
            [
                start,
                "Check the fil",
                "es first: tok",
                "en=abc123 and +1416",
                "5550199 then",
                " run ls.",
                {
                    "event": "assistant_message",
                    "message": {
                        "role": "assistant",
                        "content": [
                            thinking(first) | {"signature": SECRET_MARKS[0]},
                            {"type": "redacted_thinking", "data": SECRET_MARKS[1]},
                            {"type": "tool_use", "tool_call": call},
                        ],
                    },
                },
                {"event": "tool_start", "tool_call": call},
                {"event": "tool_end", "tool_call": call, "tool_result": None},
                start | {"data": {"turn": 2, "turn_id": "w1"}},
                "Now ",
                "reply.",
                {"event": "assistant_delta", "kind": "assistant", "delta": "done"},
                {"event": "agent_end"},
            ]
        )
        for frame in frames:
            await within(runner._publish_live("root", "stream-1", frame))
        live = [view for kind, view in views if kind == "reasoning"]
        ids = list(dict.fromkeys(view["id"] for view in live))
        assert ids == [reasoning_id("root", "w1", 0), reasoning_id("root", "w1", 1)]
        texts = [reasoning_text(live, id) for id in ids]
        assert texts == [
            "Check the files first: token=[redacted] and [phone] then run ls.",
            "Now reply.",
        ]
        sent = repr(live)
        assert not [part for part in ("abc", "1416", "tok ") if part in sent], (
            "a word is sent only when the redactor can see all of it"
        )
        assert {view["provider_summary"] for view in live} == {False}
        kinds = [kind for kind, _ in views]
        assert kinds.index("tool") > max(
            i for i, (kind, view) in enumerate(views) if view.get("id") == ids[0]
        ), "a run's last text goes before the step it led to"

        peer.history.extend(
            [
                *main_wake("w1")[:-2],
                {
                    "id": "think-1",
                    "role": "assistant",
                    "content": [
                        thinking(first),
                        {"type": "tool_use", "tool_call": call},
                    ],
                },
                tool_result("c1"),
                {
                    "id": "think-2",
                    "role": "assistant",
                    "content": [
                        thinking("Now reply."),
                        {"type": "text", "text": "done"},
                    ],
                },
                main_end("w1"),
            ]
        )
        views.clear()
        await runner.run(until_idle())
        committed = [
            view
            for kind, view in views
            if kind == "message" and view["role"] == "reasoning"
        ]
        assert [(view["id"], view["text"]) for view in committed] == list(
            zip(ids, texts)
        ), "the committed row replaces the live block: same id, same text"
        assert {view["tool"] is None for view in committed} == {True}
        assert [view["reasoning"] for view in committed] == [
            {"provider_summary": False, "clipped": False}
        ] * 2
        assert not [m for m in SECRET_MARKS if m in sent + repr(views)]
        assert not [m for m in SECRET_MARKS if m in dump_database()]

    run_peer(tmp_path, test, MainPeer)


def test_interrupted_reasoning_takes_its_live_row_id(tmp_path, monkeypatch):
    """History has no turn_start of a delivery turn, so an interrupted part
    knows only its delivery. Its reasoning rows still take the served turn id
    the live views used (proven from the echo and the turn_start), so the web
    swaps the open block in place instead of showing it twice."""
    monkeypatch.setenv("NM_AGENT_PROVIDER", "claude")

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        views = []

        async def publish(_, kind, view):
            views.append((kind, view))

        item = await main.enqueue(inbound("think"))
        await main.claim_next()
        active = await main.active()
        runner = runner_for(main, path, publish=publish)
        text = "Let me look at the files first."
        frames = live_frames(
            [
                {"event": "user_message", "delivery_id": item.delivery_id},
                {
                    "event": "turn_start",
                    "data": {"turn": 1, "cause": None, "turn_id": "t-live"},
                },
                "Let me look ",
                "at the files first.",
                {
                    "event": "assistant_message",
                    "message": {"role": "assistant", "content": [thinking(text)]},
                },
            ]
        )
        for frame in frames:
            runner._track_foreground(frame, active)
            await within(runner._publish_live("root", "stream-1", frame))
        live = [view for kind, view in views if kind == "reasoning"]
        assert {view["id"] for view in live} == {reasoning_id("root", "t-live", 0)}

        # zeta stops without a terminal: the idle open tail is interrupted.
        peer.delivered.add(item.delivery_id)
        turn = f"delivery-{item.delivery_id}"
        peer.history.extend(
            [
                *delivery_rows(turn, item.delivery_id),
                {"id": "think-1", "role": "assistant", "content": [thinking(text)]},
            ]
        )
        views.clear()
        await runner.run(until_idle())
        assert (await main.ended(item.id))["reason"] == "interrupted"
        committed = [
            (view["id"], view["text"])
            for kind, view in views
            if kind == "message" and view["role"] == "reasoning"
        ]
        assert committed == [(reasoning_id("root", "t-live", 0), text)], (
            "the interrupted row takes the live block's id"
        )

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("channel", ["web", "imessage"])
@pytest.mark.parametrize("reason", ["user_stop", "disconnect", "error", "completed"])
def test_turn_without_reply_or_requested_stop_gets_one_failure_notice(
    tmp_path, channel, reason
):
    """A turn that ends with no reply and no stop request is never silent.

    Live 2026-12-18: zeta ended a web turn as user_stop with nobody asking,
    and the event closed with no reply on any channel.
    """

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("quiet", channel=channel))
        await main.claim_next()
        turn = f"delivery-{item.delivery_id}"
        peer.delivered.add(item.delivery_id)
        peer.history.extend(
            [*delivery_rows(turn, item.delivery_id), *ended_turn(turn, reason)]
        )
        for _ in range(2):  # a restart replays the same terminal once
            runner = runner_for(await MainThread.open(), path)
            await asyncio.wait_for(runner.run(until_idle()), 10)
            await assert_runner_closed(peer, runner)
            notice = "could not complete this request; please try again"
            replies = rows("SELECT text FROM messages WHERE role='assistant'")
            if channel == "web":
                assert replies == [{"text": notice}], "one web notice"
                assert outbound() == []
            else:
                assert replies == []
                assert outbound() == [
                    {"event_id": item.id, "channel": "imessage", "payload": notice}
                ], "one text notice"
            assert rows("SELECT state FROM main_thread_events") == [{"state": "failed"}]
            assert (await main.checkpoint())["block"] is None

    run_peer(tmp_path, test, StopPeer)


def test_transient_history_unavailable_keeps_the_controller(tmp_path, monkeypatch):
    """Live 2026-12-18: one retryable state_unavailable on the join dropped the
    controller in the middle of a turn. Retry the join on the same connection."""
    monkeypatch.setattr(zeta_client, "HISTORY_RETRY_DELAYS", (0, 0), raising=False)

    class FlakyPeer(MainPeer):
        def __init__(self):
            super().__init__()
            self.flaky = 0

        def apply(self, method, params):
            if method == "session_history_and_subscribe" and self.flaky:
                self.flaky -= 1
                return {
                    "error": {
                        "code": -32005,
                        "message": "state unavailable",
                        "data": {"code": "state_unavailable", "retryable": True},
                    }
                }
            return super().apply(method, params)

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        hellos = [m for m, _ in peer.calls].count("hello")
        peer.flaky = 2
        item = await main.enqueue(inbound("steady"))
        runner = runner_for(await MainThread.open(), path)
        await asyncio.wait_for(runner.run(until_idle()), 10)
        await assert_runner_closed(peer, runner)
        assert [m for m, _ in peer.calls].count("hello") == hellos + 1
        assert (await main.checkpoint())["block"] is None
        assert peer.sends == [item.delivery_id]

    run_peer(tmp_path, test, FlakyPeer)


def say(id, text):
    return {"id": id, "role": "assistant", "content": [{"type": "text", "text": text}]}


async def signaled(event):
    try:
        await asyncio.wait_for(event.wait(), 5)
    except TimeoutError:
        return False
    return True


def attach(main, path, waiting):
    """Run a runner until idle; `waiting` is set each time it waits for a turn."""
    runner = runner_for(main, path)
    wait = runner._wait_for_turn

    async def wait_for_turn(*args):
        waiting.set()
        await wait(*args)

    runner._wait_for_turn = wait_for_turn
    return asyncio.create_task(runner.run(until_idle()))


def test_a_running_text_turn_texts_its_first_interim_reply_before_the_end(tmp_path):
    """NM-257 S3b: the preamble before a call is texted while the turn runs.

    The live tool_start makes the runner read durable history again; a
    restart mid-turn, the end, and a later replay keep exactly those rows.
    """

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("long", channel="imessage"))
        await main.claim_next()
        turn = f"delivery-{item.delivery_id}"
        peer.delivered.add(item.delivery_id)
        peer.running_turn = True
        peer.history.extend(delivery_rows(turn, item.delivery_id))
        waiting = asyncio.Event()
        interim = {"event_id": item.id, "channel": "imessage", "payload": "looking"}
        task = attach(main, path, waiting)
        try:
            await asyncio.wait_for(waiting.wait(), 10)
            assert outbound() == []
            peer.history.extend([say("pre", "looking"), tool_use("c1")])
            waiting.clear()
            await peer.push("assistant_delta", kind="assistant", delta="looking")
            await peer.push(
                "tool_start",
                tool_call={"id": "c1", "name": "bash", "arguments": {}},
                started_at=START,
            )
            assert await signaled(waiting), "the call start makes it read history"
            assert outbound() == [interim], "texted before the turn ends"
            assert (await main.active()).id == item.id
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        waiting.clear()
        task = attach(main, path, waiting)  # a restart mid-turn: same rows
        try:
            await asyncio.wait_for(waiting.wait(), 10)
            assert outbound() == [interim]
            peer.history.extend(
                [tool_result("c1", **TIMED), say("final", "done"), main_end(turn)]
            )
            peer.running_turn = False
            await peer.push("agent_end")
            await asyncio.wait_for(task, 10)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        final = interim | {"payload": "done"}
        assert outbound() == [interim, final], "the end adds only the final reply"
        assert (await main.ended(item.id))["reason"] == "completed"
        await asyncio.wait_for(runner_for(main, path).run(until_idle()), 10)
        assert outbound() == [interim, final], "a replay adds nothing"
        web = rows("SELECT text FROM messages WHERE role='assistant' ORDER BY rowid")
        assert [row["text"] for row in web] == ["looking", "done"]

    run_peer(tmp_path, test, StopPeer)


def test_interim_due_reads_history_only_when_a_text_can_be_decided():
    runner = runner_for(None, None)
    reply = {"event": "assistant_delta", "kind": "assistant", "delta": "x"}
    start = live_tool("tool_start", "c1", {}) | {"started_at": START}
    later = "2026-12-18T10:10:00.000000+00:00"
    ended = "2026-12-18T10:10:01.000000+00:00"

    def end(started):
        result = tool_result("c1", started_at=started, ended_at=ended)
        return live_tool("tool_end", "c1", {}, result["tool_result"])

    assert not runner._interim_due(reply) and not runner._replied
    runner._interim = main_thread.Interim(True, None)
    assert not runner._interim_due(start), "no reply streamed yet"
    assert not runner._interim_due(reply | {"agent_instance_id": "root:1"})
    assert not runner._interim_due(reply) and runner._replied
    assert runner._interim_due(start), "the first interim: its call started"
    due = datetime.fromisoformat(START) + main_thread.INTERIM_GAP
    runner._interim = main_thread.Interim(False, due)
    assert not runner._interim_due(start | {"started_at": later})
    assert not runner._interim_due(end(START)), "inside the gap"
    assert runner._interim_due(end(later)), "past the gap"
    runner._interim = main_thread.Interim(False, None)
    assert runner._interim_due(end(START)), "the last texted call's timing is unknown"


def test_a_running_wake_of_a_text_texts_its_first_interim_reply(tmp_path):
    """A completion turn of text-started work texts its preamble mid-turn too."""

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        runner = runner_for(main, path)
        item = await main.enqueue(inbound("work", channel="imessage"))
        await main.cancel(item.id, channel="web", expect="queued")
        work = {"kind": "child_run", "id": "root:1"}
        cause = await runner.register_cause(item.id, work=work, context={"data": None})
        wake = main_wake("w1", [{"work": work, "correlation_key": cause}])
        peer.running_turn = True
        peer.history.extend([*wake[:-2], say("pre", "checking"), tool_use("c1")])
        waiting = asyncio.Event()
        task = attach(main, path, waiting)
        try:
            await asyncio.wait_for(waiting.wait(), 10)
            interim = {
                "event_id": item.id,
                "channel": "imessage",
                "payload": "checking",
            }
            assert outbound() == [interim], "texted while the wake runs"
            assert wake_rows() == [], "ownership is claimed at the end"
            peer.history.extend(
                [tool_result("c1", **TIMED), say("final", "done"), main_end("w1")]
            )
            peer.running_turn = False
            await peer.push("agent_end")
            await asyncio.wait_for(task, 10)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert outbound() == [interim, interim | {"payload": "done"}]
        assert wake_rows() == [{"event_id": item.id}]

    run_peer(tmp_path, test, StopPeer)
