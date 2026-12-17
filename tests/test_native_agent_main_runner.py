"""Fault injection against a dormant runner and a private Unix-socket peer."""

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from threading import Event

import pytest
from nm_core.db import connect
from nm_svc_agent import main_thread
from nm_svc_agent.main_thread import MainThread, Presentation
from nm_svc_agent.zeta_client import (
    FEATURES,
    Z1_FEATURE,
    Z3_FEATURE,
    Client,
    MainThreadRunner,
    PublicationFailed,
    Unavailable,
    delivery_policy,
)
from test_native_agent import Peer, run_peer
from test_native_agent_main_thread import (
    TEST_BUDGET,
    bind_fixture,
    budget_snapshot,
    inbound,
    rows,
)


def runner_for(main, path, **kwargs):
    return MainThreadRunner(main, path, tree_budget=TEST_BUDGET, **kwargs)


def policy_row(turn, authority):
    return {
        "id": f"{turn}:policy",
        "role": "system",
        "event": "delivery_tool_policy_changed",
        "data": delivery_policy(authority)[1],
    }


class MainPeer(Peer):
    """A private JSON-RPC peer. Durable effects survive connection replacement."""

    def __init__(self):
        super().__init__()
        self.enforce = True
        self.calls = []
        self.delivered = set()
        self.registrations = {}
        self.version = "1.2"
        self.extra_features = [Z1_FEATURE, Z3_FEATURE]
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
            case "hello":
                assert "notification_context_v1" in params["features"]
                result = {
                    "protocol_version": self.version,
                    "instance_id": "main-peer",
                    "enforce_approvals": self.enforce,
                    "default_approval_mode": "ask",
                    "persistent_approval_grants_allowed": False,
                    "capabilities": {
                        "features": [
                            *FEATURES,
                            *self.z2_features,
                            *self.extra_features,
                        ],
                        "requests": self.z2_requests,
                    },
                }
            case "mcp_server_list":
                assert params == {"scope": "effective"}
                result = {"data": {"items": self.mcp_servers}}
            case "resume":
                assert params["session_id"] == "root"
                assert params["session_tree_budget"] == TEST_BUDGET
                result = {
                    "session": {"session_id": "root"},
                    "session_tree_budget": budget_snapshot(self.tokens),
                }
            case "status":
                assert params == {"session_id": "root"}
                result = {"session_tree_budget": budget_snapshot(self.tokens)}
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
                    "delivery_tool_policy",
                }
                authority = (
                    "interactive"
                    if params["delivery_tool_policy"]["approval_mode"] == "ask"
                    else "read_only"
                )
                assert params["delivery_tool_policy"] == delivery_policy(authority)[0]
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
                        {
                            "id": turn,
                            "role": "user",
                            "delivery_id": delivery,
                            "content": [],
                        },
                        policy_row(turn, authority),
                        main_reply(turn, params["text"]),
                        main_end(turn),
                    ]
                )
                result = {
                    "accepted": True,
                    "session_id": "root",
                    "delivery_tool_policy": delivery_policy(authority)[1],
                }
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


def main_wake(turn, items=None, *, count=1):
    rows = [
        {
            "id": f"start-{turn}",
            "role": "system",
            "event": "turn_start",
            "data": {
                "turn": 1,
                "turn_id": turn,
                "cause": [
                    {
                        "kind": "agent_completion"
                        if items and items[0]["work"]["kind"] == "child_run"
                        else "task_exited",
                        "notification_id": f"{turn}-{i}",
                    }
                    for i in range(count)
                ],
            },
        },
        {
            "id": f"staged-{turn}",
            "role": "user",
            "content": [{"type": "text", "text": "private model context"}],
        },
    ]
    if items is not None:
        rows.append(
            {
                "id": f"staged-{turn}:notification_context_claimed",
                "role": "system",
                "event": "notification_context_claimed",
                "data": {"items": items},
            }
        )
    return [*rows, main_reply(turn, turn), main_end(turn)]


@pytest.mark.parametrize(
    "gate", ["feature", "method", "version", "malformed", "create", "policy", "mcp"]
)
def test_main_runner_blocks_without_deliveries(tmp_path, gate):

    async def test(peer, path):
        main = await MainThread.open()
        await main.enqueue(inbound("queued"))
        if gate == "feature":
            peer.z2_features = []
        elif gate == "method":
            peer.z2_requests = []
        elif gate == "version":
            peer.version = "1.1"
        elif gate == "malformed":
            peer.z2_requests = "notification_context_register"
        elif gate == "policy":
            peer.enforce = False
        elif gate == "mcp":
            peer.mcp_servers = []
        expected = {
            "create": "zeta_514_pending",
            "policy": "policy_mismatch",
            "mcp": "mcp_unavailable",
        }.get(gate, "z2_protocol")
        for _ in range(2):
            await runner_for(await MainThread.open(), path).run()
            await asyncio.wait_for(peer.closed.wait(), 5)
            checkpoint = await main.checkpoint()
            assert checkpoint["block"] == expected
            assert checkpoint["blocked_at"]
            if _ == 0:
                stamp = checkpoint["blocked_at"]
            assert checkpoint["blocked_at"] == stamp
        assert rows("SELECT state FROM main_thread_events") == [{"state": "queued"}]
        assert not peer.sends

    run_peer(tmp_path, test, MainPeer)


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
        task = asyncio.create_task(runner.run())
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
        await bind_fixture(main)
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
        await runner.run()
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
        assert (await main.next_outbound("web")).event_id == second.id
        assert not await main.ack_outbound("web", out.id)
        assert await main.ack_outbound("imessage", out.id)
        snapshot = rows("SELECT * FROM main_thread_outbound ORDER BY id")
        await runner.run()
        await assert_runner_closed(peer, runner)
        assert await main.next_outbound("imessage") is None
        assert rows("SELECT * FROM main_thread_outbound ORDER BY id") == snapshot
        assert len(rows("SELECT id FROM messages")) == 5
        assert not rows("SELECT * FROM approvals")

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("fault", (*RPC_FAULTS, None))
def test_main_runner_z2_registration_replays_once(tmp_path, monkeypatch, fault):

    async def test(peer, path):
        main = await MainThread.open()
        await bind_fixture(main)
        source = await main.enqueue(inbound("source", channel="imessage"))
        await main.cancel(source.id)  # No input dispatch in this registration test.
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
                "SELECT event_id,authority,channel,external_thread,state FROM main_thread_causes"
            ) == [
                {
                    "event_id": source.id,
                    "authority": "read_only",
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
            await runner_for(main, path).run()
            assert (await main.checkpoint())["block"] is None
        assert rows("SELECT state FROM main_thread_causes") == [{"state": "accepted"}]
        assert len(peer.registrations) == 1
        assert len(rows("SELECT * FROM main_thread_wakes")) == 1
        out = await main.next_outbound("imessage")
        assert out.event_id == source.id and out.payload == "registered"
        assert await main.next_outbound("web") is None
        assert rows("SELECT text FROM messages") == [{"text": "registered"}]
        assert rows("SELECT id FROM main_thread_events") == [{"id": source.id}]
        assert not rows("SELECT * FROM approvals")
        assert not peer.sends

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize(
    "case",
    ["unknown", "malformed", "mixed", "partial", "retired", "same-route", "reverse"],
)
def test_main_runner_z2_routes_only_proven_causes(tmp_path, case):

    async def test(peer, path):
        main = await MainThread.open()
        await bind_fixture(main)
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
            await main.cancel(receipt.id)  # Only replay notification work in this test.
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
            await runner_for(await MainThread.open(), path).run()
        wake = rows(
            "SELECT event_id,authority,format,verbosity,max_chunk_chars FROM main_thread_wakes ORDER BY rowid"
        )
        if case == "same-route":
            out = await main.next_outbound("imessage")
            assert out.presentation == Presentation(
                format="plain_text", verbosity="short", max_chunk_chars=480
            )
            assert wake[0]["authority"] == "read_only"
        elif case == "reverse":
            assert (await main.next_outbound("web")).payload == "second"
            assert (await main.next_outbound("imessage")).payload == "first"
        else:
            assert not await main.next_outbound("imessage")
            assert not await main.next_outbound("web")
            assert wake == [
                {
                    "event_id": None,
                    "authority": "read_only",
                    "format": None,
                    "verbosity": None,
                    "max_chunk_chars": None,
                }
            ]
            assert rows("SELECT text FROM messages") == [{"text": "completion"}]
        assert not rows("SELECT * FROM approvals")
        assert len(rows("SELECT id FROM main_thread_events")) == 2
        assert not peer.sends
        if case == "retired":
            assert (
                rows("SELECT state FROM main_thread_causes")
                == [{"state": "retired"}] * 2
            )
            assert (await main.checkpoint())["block"] == None

    run_peer(tmp_path, test, MainPeer)


def test_main_runner_replays_after_live_terminal(tmp_path):

    async def test(peer, path):
        main = await MainThread.open()
        await bind_fixture(main)
        queued = await main.enqueue(inbound("after wake"))
        peer.history.extend(main_wake("uncorrelated"))
        peer.hold_turn = True
        await runner_for(main, path).run()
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
        assert len(rows("SELECT id FROM main_thread_outbound")) == 1

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("fault", ["cancel-before", "suspend", "before"])
def test_main_runner_socket_connect_cleanup(tmp_path, monkeypatch, fault):

    async def test(peer, path):
        main = await MainThread.open()
        await bind_fixture(main)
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
            task = asyncio.create_task(runner.run())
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
        await runner_for(await MainThread.open(), path).run()
        assert peer.sends == [receipt.delivery_id]

    run_peer(tmp_path, test, MainPeer)


def test_main_runner_drains_100_fifo_one_active_with_exact_and_changed_duplicates(
    tmp_path,
):

    async def test(peer, path):
        main = await MainThread.open()
        await bind_fixture(main)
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
        await asyncio.gather(*(runner.run() for _ in range(3)))
        await assert_runner_closed(peer, runner)
        assert sent == peer.sends == [receipts[i].delivery_id for i in expected]
        assert rows(
            "SELECT event_id,payload FROM main_thread_outbound ORDER BY seq"
        ) == [{"event_id": receipts[i].id, "payload": f"input {i}"} for i in expected]
        assert len(rows("SELECT id FROM messages")) == 200
        assert not rows("SELECT id FROM main_thread_wakes")

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("case", ["delivery", "z2"])
@pytest.mark.parametrize("fault", RPC_FAULTS)
def test_main_runner_live_receive_replays_terminal(tmp_path, monkeypatch, case, fault):

    async def test(peer, path):
        main = await MainThread.open()
        await bind_fixture(main)
        source = await main.enqueue(
            inbound("source", channel="imessage", route="direct")
        )
        runner = runner_for(main, path)
        if case == "z2":
            await main.cancel(source.id)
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
                {"id": "input", "role": "user", "delivery_id": source.delivery_id},
                policy_row("turn", "read_only"),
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
            task = asyncio.create_task(runner.run())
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
        await restarted.run()
        out = await main.next_outbound("imessage")
        assert (out.event_id, out.external_thread, out.payload) == (
            source.id,
            "direct",
            "done" if case == "delivery" else "wake",
        )
        assert (await main.next_outbound("web")).event_id == queued.id
        assert peer.sends == [queued.delivery_id]
        assert (await main.checkpoint())["block"] is None
        snapshot = rows("SELECT id,event_id FROM main_thread_outbound ORDER BY id")
        await restarted.run()
        await assert_runner_closed(peer, restarted)
        assert (
            rows("SELECT id,event_id FROM main_thread_outbound ORDER BY id") == snapshot
        )
        assert len(rows("SELECT id FROM main_thread_wakes")) == (case == "z2")
        assert not rows("SELECT * FROM approvals")

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("fault", RPC_FAULTS)
def test_main_runner_terminal_commit_and_next_claim(tmp_path, monkeypatch, fault):

    async def test(peer, path):
        main = await MainThread.open()
        await bind_fixture(main)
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

        async def project_terminal(session, cursor, turns, next_cursor):
            if not turns:
                return await project(session, cursor, turns, next_cursor)
            if fault == "cancel-before":
                await cancel_here()
            if fault == "before":
                raise sqlite3.OperationalError("projection unavailable")
            await project(session, cursor, turns, next_cursor)
            if fault == "success-cancel":
                await cancel_here()
            if fault == "after":
                raise sqlite3.OperationalError("local commit result lost")

        with monkeypatch.context() as patch:
            patch.setattr(main, "project", project_terminal)
            if fault == "suspend":
                patch.setattr(main_thread, "_project_turn", project_suspended)
            task = asyncio.create_task(runner.run())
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
        await restarted.run()
        await assert_runner_closed(peer, restarted)
        assert peer.sends == [first.delivery_id, after.delivery_id]
        assert (await main.next_outbound("imessage")).event_id == first.id
        if committed:
            assert await main.next_outbound("imessage") == prior
        assert (await main.next_outbound("web")).event_id == after.id
        assert len(rows("SELECT id FROM main_thread_outbound")) == 2
        assert len(rows("SELECT id FROM messages")) == 4
        assert (await main.checkpoint())["block"] is None

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("phase", ["before-register", "while-suspended"])
def test_main_runner_stage_first_does_not_forge_route(tmp_path, monkeypatch, phase):

    async def test(peer, path):
        main = await MainThread.open()
        await bind_fixture(main)
        source = await main.enqueue(
            inbound("source", channel="imessage", route="direct")
        )
        runner = runner_for(main, path)
        await runner.run()  # Establish the actual source event; ack only its own reply.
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
            await restarted.run()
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
            assert not rows("SELECT * FROM approvals")
            snapshot = rows("SELECT id,event_id,authority FROM main_thread_wakes")
            assert len(snapshot) == 1
            assert (
                snapshot[0]["event_id"] is None
                and snapshot[0]["authority"] == "read_only"
            )
            assert wakes is None or snapshot == wakes
            wakes = snapshot
        later = await restarted.enqueue(inbound("later"))
        await runner_for(main, path).run()
        assert peer.sends == [source.delivery_id, later.delivery_id]
        assert not peer.registrations

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("terminal", ["completed", "user_stop"])
def test_main_runner_unprovable_abort_blocks_once_then_observes_terminal(
    tmp_path, monkeypatch, terminal
):

    async def test(peer, path):
        main = await MainThread.open()
        await bind_fixture(main)
        first = await main.enqueue(inbound("active"))
        following = await main.enqueue(inbound("next", stamp=1))
        assert (await main.claim_next()).id == first.id
        assert await main.cancel(first.id)
        peer.delivered.add(first.delivery_id)
        peer.running_turn = True
        peer.history.append(
            {"id": "input", "role": "user", "delivery_id": first.delivery_id}
        )
        peer.history.append(policy_row("input", "interactive"))
        for stamp in ("first block", "must not replace first block"):
            monkeypatch.setattr(main_thread, "now", lambda stamp=stamp: stamp)
            runner = runner_for(await MainThread.open(), path)
            await runner.run()
            await assert_runner_closed(peer, runner)
            checkpoint = await main.checkpoint()
            assert checkpoint["block"] == "abort_target_unproven"
            assert checkpoint["blocked_at"] == "first block"
            assert checkpoint["blocked_event"] == first.id
            assert (await main.active()).state == "running"
            assert not peer.sends
            assert not rows("SELECT id FROM messages")
        # The announced abort is session/foreground scoped, not guarded by delivery
        # identity. Do not invoke it or speculate about its outcome (RPC a–e n/a).
        assert not any(method == "abort" for method, _ in peer.calls)
        peer.running_turn = False
        end = main_end("turn")
        end["data"]["reason"] = terminal
        peer.history.append(end)
        runner = runner_for(await MainThread.open(), path)
        await runner.run()
        await assert_runner_closed(peer, runner)
        assert peer.sends == [following.delivery_id]
        assert rows("SELECT state FROM main_thread_events ORDER BY seq") == [
            {"state": "completed" if terminal == "completed" else "cancelled"},
            {"state": "completed"},
        ]
        assert not rows("SELECT * FROM main_thread_aborts")
        assert (await main.checkpoint())["block"] is None

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("fault", RPC_FAULTS)
def test_main_runner_durable_block_commit(tmp_path, monkeypatch, fault):

    async def test(peer, path):
        main = await MainThread.open()
        await bind_fixture(main)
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
            task = asyncio.create_task(runner.run())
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
            await runner.run()
            await assert_runner_closed(peer, runner)
            assert (await main.checkpoint())["blocked_at"] == expected
            assert (await main.checkpoint())["block"] == "z2_protocol"
        assert [method for method, _ in peer.calls] == ["hello"] * 3
        peer.z2_features = ["notification_context_v1"]
        await runner.run()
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
        await bind_fixture(main)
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
            task = asyncio.create_task(runner.run())
            try:
                await asyncio.wait_for(waiting.wait(), 5)
                assert peer.sends == [first.delivery_id]
                if fault == "suspend":
                    # A scheduler wake cancelled before it gets the lock never
                    # acquires a second controller or consumes queued input.
                    pending_wake = asyncio.create_task(runner.run())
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
        out = await main.next_outbound("web")
        main = await MainThread.open()
        runner = runner_for(main, path)
        await runner.run()
        await assert_runner_closed(peer, runner)
        assert peer.sends == [first.delivery_id]
        assert await main.next_outbound("web") == out

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize(
    "case", ["invalid-text", "cancel-queued", "cancel-dispatching"]
)
def test_main_runner_only_skips_the_unsubmitted_event(tmp_path, monkeypatch, case):
    async def test(peer, path):
        main = await MainThread.open()
        await bind_fixture(main)
        event = inbound("skipped", channel="imessage")
        if case == "invalid-text":
            event = replace(event, text="")
        first = await main.enqueue(event)
        next_event = await main.enqueue(inbound("next", stamp=1))
        if case == "cancel-queued":
            assert await main.cancel(first.id)
        if case == "cancel-dispatching":
            call = Client.call

            async def cancel_after_claim(client, method, **params):
                result = await call(client, method, **params)
                if (
                    method == "delivery_status"
                    and params["delivery_id"] == first.delivery_id
                ):
                    assert (await main.active()).state == "dispatching"
                    assert await main.cancel(first.id)
                return result

            monkeypatch.setattr(Client, "call", cancel_after_claim)
        runner = runner_for(main, path)
        await runner.run()
        await assert_runner_closed(peer, runner)
        assert peer.sends == [next_event.delivery_id]
        assert rows("SELECT state FROM main_thread_events ORDER BY seq") == [
            {"state": "failed" if case == "invalid-text" else "cancelled"},
            {"state": "completed"},
        ]
        assert not rows("SELECT * FROM main_thread_aborts")
        assert not await main.next_outbound("imessage")
        assert (await main.next_outbound("web")).event_id == next_event.id

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("kind", ["message", "runner_status"])
@pytest.mark.parametrize("fault", RPC_FAULTS)
def test_main_runner_post_commit_publication(tmp_path, monkeypatch, kind, fault):
    async def test(peer, path):
        main = await MainThread.open()
        await bind_fixture(main)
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
                else data.get("block") == "z2_protocol"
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
                    assert out == [{"id": data["id"]}]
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
        task = asyncio.create_task(runner.run())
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
        await restarted.run()
        await assert_runner_closed(peer, restarted)
        assert failed_id in sent
        assert attempted.count(failed_id) == (1 if fault == "cancel-before" else 2)
        if kind == "runner_status":
            assert not peer.sends
            await (
                restarted.run()
            )  # Same block: no new event ID or repeated publication.
            await assert_runner_closed(peer, restarted)
            assert attempted.count(failed_id) == (1 if fault == "cancel-before" else 2)
            assert [event for event, _ in sent if event == "runner_status"] == [
                "runner_status"
            ]
            peer.z2_features = ["notification_context_v1"]
            await restarted.run()
            await assert_runner_closed(peer, restarted)
        else:
            assert await main.next_outbound("imessage") == out
        assert peer.sends == [first.delivery_id, following.delivery_id]
        assert (await main.next_outbound("web")).event_id == following.id
        assert not rows("SELECT * FROM approvals")
        assert len(rows("SELECT id FROM main_thread_outbound")) == 2
        assert len(rows("SELECT id FROM messages")) == 4
        assert {identity for event, identity in sent if event == "message"} == {
            row["id"] for row in rows("SELECT id FROM messages")
        }
        assert (await main.checkpoint())["block"] is None

    run_peer(tmp_path, test, MainPeer)


def test_bound_runner_admits_out_of_order_status(tmp_path, monkeypatch):
    monkeypatch.setattr(main_thread, "now", lambda: "2026-12-20T12:00:00Z")

    async def test(peer, path):
        main = await MainThread.open()
        await bind_fixture(main)
        peer.history.extend(main_wake("prior work")[:-1])
        peer.running_turn = True
        runner = runner_for(main, path)
        attached, held = asyncio.Event(), asyncio.Event()
        wait, write = runner._wait_for_turn, peer.write
        delayed = None

        async def wait_for_turn(*args):
            attached.set()
            await wait(*args)

        async def delay_older_status(writer, frame):
            nonlocal delayed
            budget = frame.get("result", {}).get("session_tree_budget", {})
            if budget.get("used", {}).get("tokens") == 100:
                delayed = (writer, frame)
                held.set()
                return
            await write(writer, frame)

        def usage():
            return rows("SELECT snapshot FROM main_thread_tree_usage")

        monkeypatch.setattr(runner, "_wait_for_turn", wait_for_turn)
        monkeypatch.setattr(peer, "write", delay_older_status)
        web, text = inbound("web"), inbound("text", channel="imessage")
        running = asyncio.create_task(runner.run())
        older = None
        try:
            await asyncio.wait_for(attached.wait(), 3)
            peer.tokens = 100
            older = asyncio.create_task(runner.enqueue(web))
            await asyncio.wait_for(held.wait(), 3)
            peer.tokens = 200
            newer = await asyncio.wait_for(runner.enqueue(text), 3)
            committed = usage()
            assert json.loads(committed[0]["snapshot"])["used"]["tokens"] == 200
            await write(*delayed)
            (first,) = await asyncio.wait_for(
                asyncio.gather(older, return_exceptions=True), 3
            )
            states = [
                getattr(result, "state", repr(result)) for result in (first, newer)
            ]
            assert states == ["accepted", "accepted"]
            assert await runner.enqueue(web) == first
            assert await runner.enqueue(text) == newer
            assert usage() == committed
            assert rows("SELECT accepted_events FROM main_thread_daily_admission") == [
                {"accepted_events": 2}
            ]
        finally:
            if older:
                older.cancel()
                await asyncio.gather(older, return_exceptions=True)
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
        await assert_runner_closed(peer, runner)

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("fault", RPC_FAULTS)
@pytest.mark.parametrize("method", ["resume", "status"])
def test_budget_config_status_faults(tmp_path, monkeypatch, method, fault):
    async def test(peer, path):
        main = await MainThread.open()
        receipt = await main.enqueue(inbound("budget"))
        await bind_fixture(main)
        peer.tokens = 4_550_000
        runner = runner_for(main, path)
        await interrupt_rpc(peer, runner, monkeypatch, method, fault)
        await runner_for(main, path).run()
        assert peer.sends == [receipt.delivery_id]
        assert [(w["metric"], w["percent"]) for w in await main.warnings()] == [
            ("tokens", 70),
            ("tokens", 90),
        ]
        assert (await main.checkpoint())["block"] is None
        await assert_runner_closed(peer, runner)

    run_peer(tmp_path, test, MainPeer)


def test_budget_crossing_reconnect_and_conservative_utc_baseline(tmp_path, monkeypatch):
    async def test(peer, path):
        day = "2026-12-20"
        monkeypatch.setattr(main_thread, "now", lambda: f"{day}T23:59:00Z")
        main = await MainThread.open()
        await bind_fixture(main)
        published = {}

        async def publish(_, kind, view):
            if kind == "usage_warning":
                published[view["id"]] = view

        runner = runner_for(main, path, publish=publish)
        peer.tokens = 3_500_000
        assert (await runner.enqueue(inbound("70%"))).state == "accepted"
        peer.tokens = 4_500_000
        assert (await runner.enqueue(inbound("90%"))).state == "accepted"
        peer.tokens = 5_500_000  # observed after an already-running turn overshot
        refused = await runner.enqueue(inbound("over"))
        assert refused.reason == "daily_token_limit"
        await runner.run()
        assert (await main.checkpoint())["block"] == "daily_token_limit"
        assert not peer.sends
        await runner_for(main, path, publish=publish).run()
        assert sorted(w["percent"] for w in published.values()) == [70, 90]
        peer.tokens -= 1
        await runner.run()
        assert (await main.checkpoint())["block"] == "reconciliation_invalid"
        day = "2026-12-21"
        peer.tokens = 10_500_000  # includes usage in the observation gap
        assert (await runner.enqueue(inbound("next"))).reason == "daily_token_limit"
        assert await runner.enqueue(inbound("over")) == refused
        assert rows("SELECT day,baseline FROM main_thread_token_days ORDER BY day") == [
            {"day": "2026-12-20", "baseline": 0},
            {"day": day, "baseline": 5_500_000},
        ]
        peer.tokens = TEST_BUDGET["token_limit"]
        await runner.run()
        assert (await main.checkpoint())["block"] == "tree_budget_exhausted"
        day = "2026-12-22"
        assert (
            await runner.enqueue(inbound("outer"))
        ).reason == "tree_budget_exhausted"
        await runner_for(main, path).run()
        assert (await main.checkpoint())["block"] == "tree_budget_exhausted"
        assert not peer.sends
        await assert_runner_closed(peer, runner)

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("missing", [Z1_FEATURE, Z3_FEATURE])
def test_required_z1_z3_fail_closed(tmp_path, missing):
    async def test(peer, path):
        main = await MainThread.open()
        await main.enqueue(inbound("queued"))
        await bind_fixture(main)
        peer.extra_features.remove(missing)
        runner = runner_for(main, path)
        await runner.run()
        checkpoint = await main.checkpoint()
        await runner.run()
        assert await main.checkpoint() == checkpoint
        assert checkpoint["block"] == "protocol_mismatch"
        assert not peer.sends
        await assert_runner_closed(peer, runner)

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("fault", RPC_FAULTS)
@pytest.mark.parametrize("event", ["session_tree_budget_changed", "error"])
def test_z3_live_crossing_recovers_from_authoritative_status(
    tmp_path, monkeypatch, event, fault
):
    async def check(peer, path):
        main = await MainThread.open()
        item = await main.enqueue(inbound("waiting"))
        await bind_fixture(main)
        peer.history.extend(main_wake("prior work")[:-1])
        peer.running_turn = True
        runner = runner_for(main, path)
        received, observing = asyncio.Event(), asyncio.Event()
        wait = runner._wait_for_turn
        observe = runner._observe

        async def waiting(*args):
            received.set()
            if fault == "cancel-before":
                await cancel_here()
            await wait(*args)

        async def collect(session, frame, *, sampled_after=None):
            live = sampled_after is None
            if live:
                observing.set()
                if fault == "suspend":
                    await asyncio.wait_for(asyncio.Event().wait(), 3)
                if fault == "after":
                    raise Unavailable("lost event acknowledgement")
            result = await observe(session, frame, sampled_after=sampled_after)
            if live and fault == "success-cancel":
                await cancel_here()
            return result

        monkeypatch.setattr(runner, "_wait_for_turn", waiting)
        monkeypatch.setattr(runner, "_observe", collect)
        task = asyncio.create_task(runner.run())
        try:
            await asyncio.wait_for(received.wait(), 3)
            peer.tokens = TEST_BUDGET["token_limit"] if event == "error" else 16_000_000
            snapshot = budget_snapshot(peer.tokens)
            if fault not in ("before", "cancel-before"):
                payload = {"session_tree_budget": snapshot}
                if event == "session_tree_budget_changed":
                    payload.update(
                        transition="warning",
                        metric="tokens",
                        source_session_id="root:1",
                        source_kind="background",
                    )
                frame = {
                    "event": event,
                    "session_id": "root",
                    "stream_id": f"stream-{peer.streams}",
                    "seq": 1,
                    "data": payload,
                }
                if event == "error":
                    frame["error"] = {
                        "code": "session_tree_budget_exhausted",
                        "message": "session tree usage budget exhausted",
                    }
                await peer.write(
                    peer.writer, {"jsonrpc": "2.0", "method": "event", "params": frame}
                )
                await asyncio.wait_for(observing.wait(), 3)
            elif fault == "before":
                # Budget events are best effort; no delivery before disconnect.
                peer.writer.close()
            if fault == "suspend":
                task.cancel()
            if fault in ("before", "after"):
                await asyncio.wait_for(task, 3)
            else:
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 3)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)
        peer.history.append(main_end("prior work"))
        peer.running_turn = False
        await runner_for(main, path).run()
        assert not peer.sends
        assert (await main.checkpoint())["block"] == (
            "tree_budget_exhausted" if event == "error" else "daily_token_limit"
        )
        assert [w["percent"] for w in await main.warnings()] == [70, 90]
        assert rows("SELECT state FROM main_thread_events WHERE id=?", (item.id,)) == [
            {"state": "queued"}
        ]
        await assert_runner_closed(peer, runner)

    run_peer(tmp_path, check, MainPeer)
