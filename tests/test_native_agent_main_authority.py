"""One full authority for every channel: no approval, every nm_write audited."""

import asyncio
import json
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from nm_core.manifest import discover
from nm_svc_agent._main_replay import completed_turns
from nm_svc_agent.conversations import key
from nm_svc_agent.main_thread import MainThread, ThreadInvariant
from nm_svc_agent.tools import Tools
from starlette.requests import Request
from test_native_agent_main_runner import (
    RPC_FAULTS,
    MainPeer,
    assert_runner_closed,
    cancel_here,
    delivery_rows,
    main_end,
    open_root,
    run_peer,
    runner_for,
    until_idle,
)
from test_native_agent_main_thread import inbound, legacy_conversation, rows

CHANNELS = ["web", "imessage"]
WRITE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {
        "name": "nm_write",
        "arguments": {"action": "artifact.trash", "params": {"id": "x"}},
    },
}
BASH = {"id": "call-bash", "name": "bash", "arguments": {"command": "ls"}}


class HeldPeer(MainPeer):
    """Holds the first turn open; `ask` makes zeta raise an approval request."""

    def __init__(self):
        super().__init__()
        self.ask = False
        self.pending = []
        self.decisions = []
        self.decided = asyncio.Event()
        self.started = asyncio.Event()

    def apply(self, method, params):
        if method in ("approve", "deny"):
            assert self.pending and params == {"request_id": "request", "scope": "once"}
            self.pending.clear()
            self.decisions.append(method)
            self.history.append(
                {
                    "id": "resolution",
                    "event": "approval_end",
                    "request_id": "request",
                    "data": {"decision": "deny"},
                }
            )
            self.decided.set()
            return {
                "result": {
                    "accepted": True,
                    "request_id": "request",
                    "decision": method,
                }
            }
        result = super().apply(method, params)
        if method == "send":
            self.running_turn = True
            self.history.pop()  # hold the turn before its terminal
            if self.ask:
                frame = {"request_id": "request", "tool_call": BASH, "delegated": False}
                self.pending = [frame]
                self.history.append(
                    {"id": self.history[-1]["id"], "event": "approval_request", **frame}
                )
            self.started.set()
        if method == "session_history_and_subscribe":
            result["result"]["status"]["pending_approvals"] = list(self.pending)
        return result

    def finish_turn(self, *rows):
        last_input = next(r["id"] for r in self.history if r.get("role") == "user")
        self.history += [*rows, main_end(last_input)]
        self.running_turn = False


def host_tool_rows():
    """zeta ran a host tool with no approval request: its call and result rows."""
    return [
        {
            "id": "use-bash",
            "role": "assistant",
            "content": [{"type": "tool_use", "tool_call": BASH}],
            "tool_result": None,
        },
        {
            "id": "result-bash",
            "role": "tool_result",
            "content": [],
            "tool_result": {
                "tool_call_id": BASH["id"],
                "content": "out",
                "is_error": False,
            },
        },
    ]


def harness(monkeypatch):
    tools = Tools({m.name: m for m in discover(Path.cwd())})
    calls = []
    valid = SimpleNamespace(
        name="artifact.trash",
        read_after="artifact_trash.list",
        summary="Trash an artifact (artifact.trash)",
    )

    def prepare(action, params):
        if action != "artifact.trash" or params != {"id": "x"}:
            raise ValueError
        return valid

    def execute(validated):
        assert validated is valid
        # The dispatched row commits before the effect, and has no result yet.
        dispatched = rows(
            """SELECT d.id FROM audit_events d WHERE d.type='dispatched'
            AND NOT EXISTS (SELECT 1 FROM audit_events r
                WHERE r.id=substr(d.id,1,length(d.id)-11)||':result')"""
        )
        assert len(dispatched) == 1
        calls.append(dispatched[0]["id"].removesuffix(":dispatched"))
        return {"done": True}

    monkeypatch.setattr(tools.registry, "prepare_write", prepare)
    monkeypatch.setattr(tools.registry, "execute_write", execute)
    return tools, valid, calls


async def call_mcp(tools, frame):
    body = json.dumps(frame).encode()

    async def receive():
        return {"type": "http.request", "body": body}

    token = tools.binding[1]
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        },
        receive,
    )
    response = await asyncio.wait_for(tools.endpoint(request), 5)
    return json.loads(json.loads(response.body)["result"]["content"][0]["text"])


@asynccontextmanager
async def start(peer, path, tools, channel, published):
    async def publish(_, kind, view):
        published.append(kind)

    main = await MainThread.open()
    item = await main.enqueue(inbound("work", channel=channel))
    runner = runner_for(main, path, tools=tools, publish=publish)
    task = asyncio.create_task(runner.run(until_idle()))
    try:
        await asyncio.wait_for(peer.started.wait(), 5)
        yield main, item, runner, task
    finally:
        # A failed assertion must not leave the runner connected to the peer.
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def finish(peer, runner, task, *rows):
    peer.finish_turn(*rows)
    await peer.live_terminal()
    await asyncio.wait_for(task, 5)
    await assert_runner_closed(peer, runner)


@pytest.mark.parametrize("channel", CHANNELS)
def test_every_channel_writes_and_runs_host_tools_without_approval(
    tmp_path, monkeypatch, channel
):
    async def check(peer, path):
        tools, _, calls = harness(monkeypatch)
        published = []
        async with start(peer, path, tools, channel, published) as (
            _,
            item,
            runner,
            task,
        ):
            value = await call_mcp(tools, WRITE)
            await finish(peer, runner, task, *host_tool_rows())
        assert value == {"ok": True, "receipt": {"done": True}}
        assert len(calls) == 1
        assert rows(
            "SELECT type,tool,result,delivery_id FROM audit_events ORDER BY rowid"
        ) == [
            {
                "type": "dispatched",
                "tool": "artifact.trash",
                "result": None,
                "delivery_id": item.delivery_id,
            },
            {
                "type": "result",
                "tool": "artifact.trash",
                "result": "done",
                "delivery_id": item.delivery_id,
            },
        ]
        assert peer.decisions == [] and "approval" not in published
        # The host tool ran without a request and stays a transcript tool row.
        tool_rows = [
            json.loads(r["tool"])
            for r in rows("SELECT tool FROM messages WHERE role='tool'")
        ]
        assert [(t["name"], t["status"]) for t in tool_rows] == [("bash", "done")]
        assert rows("SELECT state FROM main_thread_events") == [{"state": "completed"}]
        settings = [p for m, p in peer.calls if m == "set_settings"]
        assert settings and all(p["approval_mode"] == "allow" for p in settings)
        assert not any(m in ("approve", "deny") for m, _ in peer.calls)
        sends = [p for m, p in peer.calls if m == "send"]
        assert sends and all("delivery_tool_policy" not in p for p in sends)

    run_peer(tmp_path, check, HeldPeer)


@pytest.mark.parametrize("channel", CHANNELS)
def test_an_unexpected_approval_request_is_denied_and_audited(
    tmp_path, monkeypatch, channel
):
    async def check(peer, path):
        peer.ask = True
        tools, _, calls = harness(monkeypatch)
        published = []
        async with start(peer, path, tools, channel, published) as (
            _,
            item,
            runner,
            task,
        ):
            await peer.live_terminal("approval_request")
            await asyncio.wait_for(peer.decided.wait(), 5)
            await finish(peer, runner, task)
        assert peer.decisions == ["deny"] and not calls
        assert "approval" not in published
        assert rows("SELECT id,type,tool,result,delivery_id FROM audit_events") == [
            {
                "id": key("root", item.delivery_id, "approval", "request")
                + ":approval_denied",
                "type": "approval_denied",
                "tool": "bash",
                "result": "not_run",
                "delivery_id": item.delivery_id,
            }
        ]

    run_peer(tmp_path, check, HeldPeer)


@pytest.mark.parametrize("fault", RPC_FAULTS)
def test_mutation_dispatch_never_repeats_after_uncertainty(
    tmp_path, monkeypatch, fault
):
    async def check(peer, path):
        tools, validated, calls = harness(monkeypatch)
        hit, release = asyncio.Event(), Event()
        async with start(peer, path, tools, "imessage", []) as (main, _, runner, _):
            original = tools.registry.execute_write
            loop = asyncio.get_running_loop()

            def external(value):
                if fault == "before":
                    raise OSError("before effect")
                result = original(value)
                if fault == "after":
                    raise OSError("ack lost")
                if fault == "suspend":
                    loop.call_soon_threadsafe(hit.set)
                    assert release.wait(3)
                return result

            async def mutate():
                if fault == "cancel-before":
                    await cancel_here()
                return await runner._mutate(validated, [f"Bearer {tools.binding[1]}"])

            monkeypatch.setattr(tools.registry, "execute_write", external)
            if fault == "success-cancel":
                original_db = main._db

                async def db(operation, *, write=False):
                    # The external action returned, but its result cannot commit.
                    if calls and asyncio.current_task() is mutation:
                        await cancel_here()
                    return await original_db(operation, write=write)

                monkeypatch.setattr(main, "_db", db)
            mutation = asyncio.create_task(mutate())
            try:
                if fault == "suspend":
                    await asyncio.wait_for(hit.wait(), 3)
                    mutation.cancel()
                with pytest.raises((OSError, asyncio.CancelledError)):
                    await asyncio.wait_for(mutation, 3)
            finally:
                release.set()
                mutation.cancel()
                await asyncio.gather(mutation, return_exceptions=True)
        await assert_runner_closed(peer, runner)
        peer.finish_turn()
        await runner_for(main, path, tools=tools).run(until_idle())
        assert len(calls) == int(fault in ("success-cancel", "suspend", "after"))
        # A dispatched row without a result row is itself an unknown outcome.
        expected = (
            []
            if fault in ("cancel-before", "success-cancel")
            else [{"result": "unknown"}]
        )
        assert rows("SELECT result FROM audit_events WHERE type='result'") == expected
        assert len(rows("SELECT id FROM audit_events WHERE type='dispatched'")) == int(
            fault != "cancel-before"
        )

    run_peer(tmp_path, check, HeldPeer)


async def exercise_legacy(conversation, suffix, previous):
    from fixtures.agent_pre_slice3_reader import Approvals, _Database, message

    store = _Database()
    store.initialize()
    journal = Approvals(store, "legacy-pin")
    if conversation is None:
        conversation = legacy_conversation("Legacy")
    delivery = f"delivery-{suffix}"
    msg = message(f"msg-{suffix}", "user", "legacy transcript", delivery_id=delivery)
    msg["created_at"] = "2040-01-01T00:00:00Z"
    store.start(conversation, "legacy-session", msg, "engine", None, "Legacy")
    store.tokens("2040-01-01", 12, 3)
    assert store.daily("2040-01-01") == (
        previous + 1,
        (previous + 1) * 12,
        (previous + 1) * 3,
    )
    id = f"legacy-{suffix}"
    view = {
        "id": id,
        "conversation_id": conversation,
        "tool": "legacy.write",
        "action": "Legacy mutation",
        "call_id": id,
        "created_at": msg["created_at"],
        "state": "pending",
        "decided_at": None,
    }
    store.propose(
        conversation,
        message(id, "tool", "legacy write"),
        journal.proposal,
        view,
        "legacy-session",
        id,
        delivery,
        "legacy-digest",
        "legacy.read",
    )
    journal._write(journal.intent, (id, "legacy-session", delivery, "approve", "a"))
    journal._write(journal.resolve, (id, "approved"))
    journal._write(journal.claim, (conversation, "legacy.write", "legacy-digest"))
    journal._write(journal.result, (id, "done"))
    return conversation


def test_legacy_approval_rows_stay_readable_and_rollback_opens(tmp_path, monkeypatch):
    async def check(peer, path):
        legacy = await exercise_legacy(None, "before", 0)
        legacy_rows = rows("SELECT * FROM approvals")
        legacy_audit = rows("SELECT * FROM audit_events")
        tools, _, calls = harness(monkeypatch)
        async with start(peer, path, tools, "web", []) as (main, _, runner, task):
            await call_mcp(tools, WRITE)
            await finish(peer, runner, task)
        assert len(calls) == 1
        assert rows("SELECT * FROM approvals") == legacy_rows
        assert (
            rows("SELECT * FROM audit_events WHERE conversation_id=?", (legacy,))
            == legacy_audit
        )
        written = rows(
            "SELECT approval_id,decision FROM audit_events WHERE conversation_id=?",
            (main.conversation_id,),
        )
        assert written == [{"approval_id": None, "decision": None}] * 2
        await exercise_legacy(legacy, "migrated", 1)
        fixture = Path(__file__).with_name("fixtures") / "agent_pre_slice3_reader.py"
        rollback = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-I", str(fixture), legacy, main.conversation_id],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        assert rollback.returncode == 0, rollback.stderr

    run_peer(tmp_path, check, HeldPeer)


# Durable history from before approvals were removed keeps these rows.
def carrier_turn(turn, delivery):
    """A web turn whose approval the controller lost, as zeta e30673e08 stores it.

    Redacted from the 2026-12-17 outage history: zeta persists the approval
    request as a synthetic assistant row repeating the pending tool_use, which
    history projects under the approval_request row's id. The lost controller
    aborts the approval, cancels the call, and ends the turn with disconnect.
    """
    call = {
        "id": "toolu_carrier",
        "name": "nm__nm_query",
        "arguments": {"params": {"status": "open"}, "resource": "tickets.list"},
        "arguments_truncated": False,
    }
    frame = {
        "request_id": call["id"],
        "tool_call": {k: call[k] for k in ("arguments", "id", "name")},
    }
    return [
        *delivery_rows(turn, delivery),
        {
            "id": f"{turn}:call",
            "role": "assistant",
            "content": [
                {"type": "thinking", "text": "redacted"},
                {"type": "tool_use", "tool_call": call},
            ],
            "tool_result": None,
        },
        {
            "id": f"{turn}:carrier",
            "role": "assistant",
            "content": [{"type": "tool_use", "tool_call": dict(call)}],
            "tool_result": None,
        },
        {
            "id": f"{turn}:carrier",
            "role": "system",
            "event": "approval_request",
            **frame,
            "delegated": False,
        },
        {
            "id": f"{turn}:abort",
            "role": "system",
            "event": "approval_end",
            **frame,
            "data": {"decision": "abort", "reason": "controller_disconnected"},
            "reason": "controller_disconnected",
        },
        {
            "id": f"{turn}:result",
            "role": "tool_result",
            "content": [{"type": "text", "text": "tool execution canceled"}],
            "tool_result": {
                "content": "tool execution canceled",
                "is_canceled": True,
                "is_error": True,
                "tool_call_id": call["id"],
                "content_blocks": [],
                "structured_content": None,
            },
        },
        {
            "id": f"end-{turn}",
            "role": "system",
            "event": "served_turn_end",
            "data": {"turn_id": turn, "reason": "disconnect"},
        },
    ]


class CarrierPeer(MainPeer):
    """The first send ends like the outage turn; later sends complete."""

    def apply(self, method, params):
        size = len(self.history)
        result = super().apply(method, params)
        if method == "send" and len(self.sends) == 1:
            turn = f"delivery-{params['delivery_id']}"
            self.history[size:] = carrier_turn(turn, params["delivery_id"])
        return result


def test_approval_carrier_reconciles_and_next_event_dispatches(tmp_path):
    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        web = await main.enqueue(inbound("web"))
        queued = await main.enqueue(inbound("queued", stamp=1, channel="imessage"))
        runner = runner_for(main, path)
        await runner.run(until_idle())
        await assert_runner_closed(peer, runner)
        assert (await main.checkpoint())["block"] is None
        assert peer.sends == [web.delivery_id, queued.delivery_id]
        assert rows("SELECT id,state FROM main_thread_events ORDER BY seq") == [
            {"id": web.id, "state": "failed"},
            {"id": queued.id, "state": "completed"},
        ]
        # The lost turn ended with no reply: its channel gets one notice.
        assert rows("SELECT text FROM messages WHERE role='assistant' ORDER BY rowid")[
            0
        ] == {"text": "could not complete this request; please try again"}

    run_peer(tmp_path, test, CarrierPeer)


@pytest.mark.parametrize("change", ("other_row", "changed_call", "with_text"))
def test_genuine_duplicate_tool_call_still_raises(change):
    history = carrier_turn("turn", "delivery")
    carrier = next(
        r
        for r in history
        if r["id"] == "turn:carrier" and "role" in r and r["role"] == "assistant"
    )
    if change == "other_row":
        carrier["id"] = "turn:not-an-approval"
    elif change == "changed_call":
        carrier["content"][0]["tool_call"]["arguments"] = {"resource": "other"}
    else:
        carrier["content"].append({"type": "text", "text": "reply"})
    with pytest.raises(ThreadInvariant, match="duplicate history tool call"):
        completed_turns("root", history, None, {}, "delivery", True)
