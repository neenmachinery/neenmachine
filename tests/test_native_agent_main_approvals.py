"""Faults across the dormant approval journal, not the live adapter routes."""

import asyncio
import json
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from nm_core.manifest import discover
from nm_svc_agent._main_replay import completed_turns
from nm_svc_agent.conversations import key
from nm_svc_agent.main_thread import MainThread, ThreadInvariant
from nm_svc_agent.tools import Tools
from nm_svc_agent.zeta_client import Client, Problem, PublicationFailed, Unavailable
from test_native_agent_main_runner import (
    RPC_FAULTS,
    MainPeer,
    assert_runner_closed,
    cancel_here,
    delivery_rows,
    main_end,
    main_wake,
    open_root,
    run_peer,
    runner_for,
    until_idle,
)
from test_native_agent_main_thread import inbound, legacy_conversation, rows

ACTOR = "a" * 64


class ApprovalPeer(MainPeer):
    def __init__(self):
        super().__init__()
        self.pending = []
        self.decisions = []
        self.decision = asyncio.Event()
        self.kind = "root"
        self.call = {
            "id": "call",
            "name": "nm__nm_write",
            "arguments": {"action": "artifact.trash", "params": {"id": "x"}},
        }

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
                    "data": {"decision": "allow" if method == "approve" else "deny"},
                }
            )
            self.decision.set()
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
            if self.kind in ("notification", "fallback"):
                self.history.extend(main_wake("unproven wake")[:-1])
            else:
                self.history.pop()  # hold the direct turn before its terminal
            delegated = self.kind in ("child", "recovered_child", "delegated")
            frame = {
                "request_id": "request",
                "tool_call": self.call,
                "delegated": delegated,
            }
            if delegated:
                frame["agent_instance_id"] = "root:1"
            self.pending = [frame]
            if self.kind != "stale":
                self.history.append(
                    {"id": self.history[-1]["id"], "event": "approval_request", **frame}
                )
        if method == "session_history_and_subscribe":
            result["result"]["status"]["pending_approvals"] = list(self.pending)
        return result

    def finish_turn(self):
        last_input = next(
            row["id"] for row in self.history if row.get("role") == "user"
        )
        self.history.append(
            main_end(
                last_input
                if self.kind not in ("notification", "fallback")
                else "unproven wake"
            )
        )
        self.running_turn = False


def harness(monkeypatch):
    tools = Tools({m.name: m for m in discover(Path.cwd())})
    calls = []
    valid = SimpleNamespace(
        name="artifact.trash",
        digest="digest",
        read_after="artifact_trash.list",
        preview={"reversible": True, "action": "Trash an artifact"},
    )

    def prepare(action, params):
        if action != "artifact.trash" or params != {"id": "x"}:
            raise ValueError
        return valid

    def execute(validated, id):
        assert validated is valid
        assert rows(
            "SELECT type FROM audit_events WHERE id=?", (id + ":dispatched",)
        ) == [{"type": "dispatched"}]
        calls.append(id)
        return {"done": True}

    monkeypatch.setattr(tools.registry, "prepare_write", prepare)
    monkeypatch.setattr(tools.registry, "execute_write", execute)
    return tools, valid, calls


async def start_root(peer, path, tools, publish):
    main = await MainThread.open()
    item = await main.enqueue(inbound("proposal"))
    runner = runner_for(main, path, tools=tools, publish=publish)
    return main, item, runner, asyncio.create_task(runner.run(until_idle()))


async def end_root(peer, runner, task):
    try:
        peer.finish_turn()
        await peer.live_terminal()
        await asyncio.wait_for(task, 3)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    await assert_runner_closed(peer, runner)


@pytest.mark.parametrize("fault", (None, *RPC_FAULTS))
def test_intent_before_forward_and_decision_reconnect(tmp_path, monkeypatch, fault):
    async def check(peer, path):
        tools, validated, calls = harness(monkeypatch)
        shown = asyncio.Event()

        async def publish(_, kind, view):
            if kind == "approval" and view["state"] == "pending":
                shown.set()

        main, event, runner, task = await start_root(peer, path, tools, publish)
        id = key("root", event.delivery_id, "approval", "request")
        try:
            await asyncio.wait_for(shown.wait(), 3)
            with pytest.raises(Problem) as denied:
                await runner.decide_web(id, "approve", None)
            assert denied.value.status == 403
            assert not peer.decisions
            original = Client.call

            async def call(client, name, **params):
                if name == "approve":
                    assert rows("SELECT intent FROM approvals") == [
                        {"intent": "approve"}
                    ]
                    if fault == "cancel-before":
                        await cancel_here()
                result = await original(client, name, **params)
                if name == "approve" and fault == "success-cancel":
                    await cancel_here()
                return result

            with monkeypatch.context() as patch:
                patch.setattr(Client, "call", call)
                if fault in ("before", "after", "suspend"):
                    peer.fault = ("approve", fault)
                decision = asyncio.create_task(runner.decide_web(id, "approve", ACTOR))
                try:
                    if fault == "suspend":
                        await asyncio.wait_for(peer.fault_hit.wait(), 3)
                        decision.cancel()
                    if fault is None:
                        assert (await asyncio.wait_for(decision, 3))[
                            "state"
                        ] == "approved"
                        headers = [f"Bearer {tools.binding[1]}"]
                        assert await runner._mutate(validated, headers) == {
                            "done": True
                        }
                        assert await runner._mutate(validated, headers) == {
                            "error": "approval_required"
                        }
                        assert calls == [id]
                        await end_root(peer, runner, task)
                    else:
                        with pytest.raises((asyncio.CancelledError, Unavailable)):
                            await asyncio.wait_for(decision, 3)
                finally:
                    peer.release.set()
                    decision.cancel()
                    await asyncio.gather(decision, return_exceptions=True)
            if fault is not None:
                await asyncio.wait_for(task, 3)
                await assert_runner_closed(peer, runner)
                restarted = runner_for(main, path, tools=tools)
                restart = asyncio.create_task(restarted.run(until_idle()))
                try:
                    if fault in ("success-cancel", "after"):
                        # The prior controller already got the durable effect.
                        peer.finish_turn()
                        await asyncio.wait_for(restart, 3)
                        await assert_runner_closed(peer, restarted)
                    else:
                        await asyncio.wait_for(peer.decision.wait(), 3)
                        await end_root(peer, restarted, restart)
                finally:
                    restart.cancel()
                    await asyncio.gather(restart, return_exceptions=True)
                assert (
                    not calls
                )  # reconnect never mints authority for unknown foreground
            assert peer.decisions == ["approve"]
            assert rows("SELECT state FROM approvals") == [{"state": "approved"}]
            assert rows("SELECT result FROM audit_events WHERE type='result'") == [
                {"result": "done" if fault is None else "not_run"}
            ]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    run_peer(tmp_path, check, ApprovalPeer)


def test_unsettled_notification_keeps_web_approval_pending(tmp_path, monkeypatch):
    # A background completion lands in the running web turn's segment. Its card
    # is not wake evidence, so the next replay keeps the user's approval live.
    async def check(peer, path):
        tools, validated, calls = harness(monkeypatch)
        shown, replayed = asyncio.Event(), asyncio.Event()

        async def publish(_, kind, view):
            if kind == "approval" and view["state"] == "pending":
                shown.set()

        _, event, runner, task = await start_root(peer, path, tools, publish)
        reconcile = runner._reconcile_approvals

        async def observed(*args):
            await reconcile(*args)
            replayed.set()

        runner._reconcile_approvals = observed
        id = key("root", event.delivery_id, "approval", "request")
        try:
            await asyncio.wait_for(shown.wait(), 3)
            replayed.clear()
            peer.history.append(
                {
                    "id": "notice-1",
                    "role": "system",
                    "notification": {"kind": "task_exited"},
                }
            )
            await peer.live_terminal("delivery_tool_policy_changed")
            await asyncio.wait_for(replayed.wait(), 3)
            assert peer.decisions == [], "replay denied the live web approval"
            assert rows("SELECT state FROM approvals") == [{"state": "pending"}]
            decided = await asyncio.wait_for(runner.decide_web(id, "approve", ACTOR), 3)
            assert decided["state"] == "approved"
            assert peer.decisions == ["approve"]
            headers = [f"Bearer {tools.binding[1]}"]
            assert await runner._mutate(validated, headers) == {"done": True}
            assert calls == [id]
            await end_root(peer, runner, task)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    run_peer(tmp_path, check, ApprovalPeer)


@pytest.mark.parametrize("channel", ["web", "imessage"])
@pytest.mark.parametrize(
    "kind", ["root", "child", "recovered_child", "notification", "fallback"]
)
@pytest.mark.parametrize("reconnect", [False, True])
def test_authority_cross_product(tmp_path, monkeypatch, channel, kind, reconnect):
    async def check(peer, path):
        tools, validated, calls = harness(monkeypatch)
        main = await MainThread.open()
        # Try to forge interactive ingress on iMessage. Durable channel wins.
        item = await main.enqueue(
            replace(inbound("matrix", channel=channel), authority="interactive")
        )
        peer.kind = kind
        if reconnect:
            peer.fault = ("send", "after")
            await runner_for(main, path, tools=tools).run(until_idle())
            assert not rows("SELECT * FROM approvals")
        shown = asyncio.Event()

        async def publish(_, event, __):
            if event == "approval":
                shown.set()

        runner = runner_for(main, path, tools=tools, publish=publish)
        task = asyncio.create_task(runner.run(until_idle()))
        try:
            permitted = channel == "web" and kind == "root" and not reconnect
            await asyncio.wait_for((shown if permitted else peer.decision).wait(), 3)
            assert len(rows("SELECT * FROM approvals")) == int(permitted)
            assert peer.decisions == ([] if permitted else ["deny"])
            headers = [f"Bearer {tools.binding[1]}"]
            assert await runner._mutate(validated, headers) == {
                "error": "approval_required"
            }
            assert not calls
            if permitted:
                await runner.decide_web(
                    key("root", item.delivery_id, "approval", "request"), "deny", ACTOR
                )
            await end_root(peer, runner, task)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    run_peer(tmp_path, check, ApprovalPeer)


@pytest.mark.parametrize("fault", RPC_FAULTS)
def test_mutation_dispatch_never_repeats_after_uncertainty(
    tmp_path, monkeypatch, fault
):
    async def check(peer, path):
        tools, validated, calls = harness(monkeypatch)
        shown, hit = asyncio.Event(), asyncio.Event()
        release = Event()

        async def publish(_, kind, view):
            if kind == "approval" and view["state"] == "pending":
                shown.set()

        main, event, runner, task = await start_root(peer, path, tools, publish)
        id = key("root", event.delivery_id, "approval", "request")
        try:
            await asyncio.wait_for(shown.wait(), 3)
            await runner.decide_web(id, "approve", ACTOR)
            original = tools.registry.execute_write
            loop = asyncio.get_running_loop()

            def external(value, operation):
                if fault == "before":
                    raise OSError("before effect")
                result = original(value, operation)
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
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)
        peer.finish_turn()
        await runner_for(main, path, tools=tools).run(until_idle())
        assert calls == (
            [id] if fault in ("success-cancel", "suspend", "after") else []
        )
        assert rows("SELECT result FROM audit_events WHERE type='result'") == [
            {"result": "not_run" if fault == "cancel-before" else "unknown"}
        ]
        assert len(rows("SELECT id FROM audit_events WHERE type='dispatched'")) == int(
            fault != "cancel-before"
        )
        assert peer.decisions == ["approve"]

    run_peer(tmp_path, check, ApprovalPeer)


@pytest.mark.parametrize("fault", RPC_FAULTS)
@pytest.mark.parametrize("publication", ["proposal", "result"])
def test_approval_and_result_publications_are_commit_first(
    tmp_path, monkeypatch, fault, publication
):
    async def check(peer, path):
        tools, validated, calls = harness(monkeypatch)
        shown, hit = asyncio.Event(), asyncio.Event()
        sink = {}
        identities = []

        async def publish(_, kind, view):
            proposal = kind == "approval" and view["state"] == "pending"
            result = kind == "audit" and view["type"] == "result"
            if proposal:
                shown.set()
            if (proposal and publication == "proposal") or (
                result and publication == "result"
            ):
                identities.append(view["id"])
                assert rows(
                    f"SELECT id FROM {'approvals' if proposal else 'audit_events'} WHERE id=?",
                    (view["id"],),
                )
                hit.set()
                if fault == "cancel-before":
                    await cancel_here()
                if fault == "suspend":
                    await asyncio.wait_for(asyncio.Event().wait(), 3)
                if fault == "before":
                    raise OSError("sink failed before upsert")
                sink[kind, view["id"]] = view
                if fault == "success-cancel":
                    await cancel_here()
                raise OSError("sink committed but ack lost")
            sink[kind, view["id"]] = view

        main, event, runner, task = await start_root(peer, path, tools, publish)
        id = key("root", event.delivery_id, "approval", "request")
        try:
            if publication == "result":
                await asyncio.wait_for(shown.wait(), 3)
                await runner.decide_web(id, "approve", ACTOR)
                await runner._mutate(validated, [f"Bearer {tools.binding[1]}"])
                peer.finish_turn()
                await peer.live_terminal()
            await asyncio.wait_for(hit.wait(), 3)
            if fault == "suspend":
                task.cancel()
            with pytest.raises((asyncio.CancelledError, PublicationFailed)):
                await asyncio.wait_for(task, 3)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)

        async def replay(_, kind, view):
            if (
                kind == "approval"
                and publication == "proposal"
                or kind == "audit"
                and view["type"] == "result"
                and publication == "result"
            ):
                identities.append(view["id"])
            sink[kind, view["id"]] = view

        restarted = runner_for(main, path, tools=tools, publish=replay)
        restart = asyncio.create_task(restarted.run(until_idle()))
        try:
            if publication == "proposal":
                # No lease is recovered; the same pending card becomes denied.
                await asyncio.wait_for(peer.decision.wait(), 3)
                await end_root(peer, restarted, restart)
            else:
                await asyncio.wait_for(restart, 3)
        finally:
            restart.cancel()
            await asyncio.gather(restart, return_exceptions=True)
        await assert_runner_closed(peer, restarted)
        assert len(identities) >= 2 and len(set(identities)) == 1
        assert calls == ([id] if publication == "result" else [])
        assert len(rows("SELECT * FROM approvals")) == 1
        assert len(peer.sends) == 1

    run_peer(tmp_path, check, ApprovalPeer)


@pytest.mark.parametrize(
    "problem",
    ["unknown", "delegated", "malformed", "stale", "static_denied", "irreversible"],
)
def test_ineligible_proposals_are_audited_without_cards(tmp_path, monkeypatch, problem):
    async def check(peer, path):
        tools, valid, calls = harness(monkeypatch)
        peer.kind = problem
        if problem == "unknown":
            peer.call["arguments"]["action"] = "unknown"
        elif problem == "malformed":
            peer.call["arguments"] = {
                "action": "artifact.trash",
                "params": [],
                "scope": "always",
            }
        elif problem == "static_denied":
            peer.call["name"] = "read"  # a built-in outside the card allow list
        elif problem == "irreversible":
            valid.preview["reversible"] = False
        _, _, runner, task = await start_root(peer, path, tools, None)
        try:
            await asyncio.wait_for(peer.decision.wait(), 3)
            await end_root(peer, runner, task)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert peer.decisions == ["deny"]
        assert not calls and not rows("SELECT * FROM approvals")
        assert rows("SELECT type,result FROM audit_events") == [
            {"type": "proposal_denied", "result": "not_run"}
        ]

    run_peer(tmp_path, check, ApprovalPeer)


@pytest.mark.parametrize(
    "failure", ["missing", "stale", "session", "delivery", "event"]
)
def test_mcp_denies_absent_or_mismatched_lease_before_dispatch(monkeypatch, failure):
    from starlette.requests import Request

    async def check():
        tools, _, calls = harness(monkeypatch)

        async def forbidden(*_):
            pytest.fail("MCP dispatched despite no matching lease")

        scopes = ("root", "delivery", "event")
        (binding,) = tools.begin_main("conversation", forbidden)
        tools.permit_write(scopes)
        if failure == "missing":
            tools.write_lease = None
        elif failure == "stale":
            tools.write_lease.deadline = 0
        else:
            changed = list(scopes)
            changed[("session", "delivery", "event").index(failure)] = "different"
            tools.main_scope = tuple(changed)

        async def receive():
            return {
                "type": "http.request",
                "body": b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"nm_write","arguments":{"action":"artifact.trash","params":{"id":"x"}}}}',
            }

        request = Request(
            {
                "type": "http",
                "method": "POST",
                "headers": [
                    (b"authorization", binding["headers"]["Authorization"].encode())
                ],
            },
            receive,
        )
        try:
            response = await tools.endpoint(request)
            assert b"approval_required" in response.body
            assert not calls
        finally:
            tools.end_main()

    asyncio.run(check())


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
    assert (store.detail(conversation))["messages"][0]["text"] == "legacy transcript"
    assert (store.row(conversation))["zeta_session"] == "legacy-session"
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
    assert store.pending() == [view]
    assert (
        journal._write(
            journal.intent, (id, "legacy-session", delivery, "approve", ACTOR)
        )[0]
        == id
    )
    assert journal._write(journal.resolve, (id, "approved"))[0]["state"] == "approved"
    assert (
        journal._write(journal.claim, (conversation, "legacy.write", "legacy-digest"))[
            0
        ]
        == id
    )
    journal._write(journal.result, (id, "done"))
    assert not store.pending()
    assert [
        row["type"] for row in store.audit(conversation) if row["approval_id"] == id
    ] == [
        "proposal",
        "decision",
        "dispatched",
        "result",
    ]
    return conversation


def test_additive_migration_and_rollback_open(tmp_path, monkeypatch):
    from fixtures.agent_pre_slice3_reader import _Database

    async def check(peer, path):
        legacy = await exercise_legacy(None, "before", 0)
        columns = rows("PRAGMA table_info(approvals)")
        legacy_rows = rows("SELECT * FROM approvals")
        legacy_audit = rows("SELECT * FROM audit_events")
        tools, _, calls = harness(monkeypatch)
        ready = asyncio.Event()

        async def publish(_, kind, view):
            if kind == "approval" and view["state"] == "pending":
                ready.set()

        main, event, runner, task = await start_root(peer, path, tools, publish)
        assert rows("PRAGMA table_info(approvals)") == columns
        assert (
            rows("SELECT * FROM approvals WHERE conversation_id=?", (legacy,))
            == legacy_rows
        )
        assert (
            rows("SELECT * FROM audit_events WHERE conversation_id=?", (legacy,))
            == legacy_audit
        )
        await exercise_legacy(legacy, "migrated", 1)
        try:
            await asyncio.wait_for(ready.wait(), 3)
            id = key("root", event.delivery_id, "approval", "request")
            assert [row["id"] for row in _Database.pending()] == [id]
            assert (await runner.decide_web(id, "deny", ACTOR))["state"] == "denied"
            await end_root(peer, runner, task)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert not calls and not peer.pending and not await main.active()
        assert rows(
            "SELECT type,result FROM audit_events WHERE approval_id=? ORDER BY rowid",
            (id,),
        ) == [
            {"type": "proposal", "result": None},
            {"type": "decision", "result": None},
            {"type": "result", "result": "not_run"},
        ]
        additive_schema = "SELECT name,sql FROM sqlite_master WHERE name LIKE 'main_thread%' OR name='approval_presenters' ORDER BY name"
        schema = rows(additive_schema)
        fixture = Path(__file__).with_name("fixtures") / "agent_pre_slice3_reader.py"
        rollback = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-I", str(fixture), legacy, main.conversation_id, id],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        assert rollback.returncode == 0, rollback.stderr
        assert rows(additive_schema) == schema

    run_peer(tmp_path, check, ApprovalPeer)


BUILTIN_CALLS = {
    "bash": {"command": "ls -la"},
    "run_background": {"command": "sleep 1"},
    "write": {"path": "/tmp/x", "content": "y"},
    "edit": {"path": "/tmp/x", "old_string": "a", "new_string": "b"},
    "agent": {"task": "look"},
}


class BuiltinPeer(ApprovalPeer):
    """Zeta asks to run a built-in; after an approve it runs and ends it."""

    def __init__(self):
        super().__init__()
        self.call = {"id": "call", "name": "bash", "arguments": {"command": "ls"}}

    def finish_turn(self):
        if self.decisions == ["approve"]:
            self.history += [
                {
                    "id": "use-call",
                    "role": "assistant",
                    "content": [{"type": "tool_use", "tool_call": self.call}],
                    "tool_result": None,
                },
                {
                    "id": "result-call",
                    "role": "tool_result",
                    "content": [],
                    "tool_result": {
                        "tool_call_id": "call",
                        "content": "out",
                        "is_error": False,
                    },
                },
            ]
        super().finish_turn()


async def run_denied(peer, path, monkeypatch, channel="web"):
    tools, _, _ = harness(monkeypatch)
    main = await MainThread.open()
    await main.enqueue(inbound("builtin", channel=channel))
    runner = runner_for(main, path, tools=tools)
    task = asyncio.create_task(runner.run(until_idle()))
    try:
        await asyncio.wait_for(peer.decision.wait(), 3)
        await end_root(peer, runner, task)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert peer.decisions == ["deny"]
    assert not rows("SELECT * FROM approvals")
    assert rows("SELECT type,tool,result FROM audit_events") == [
        {"type": "proposal_denied", "tool": peer.call["name"], "result": "not_run"}
    ]


@pytest.mark.parametrize(
    ("channel", "tool"),
    [("imessage", tool) for tool in sorted(BUILTIN_CALLS)] + [("web", "agent")],
)
def test_read_only_builtin_approval_is_denied_without_card(
    tmp_path, monkeypatch, channel, tool
):
    # iMessage work is read-only for every listed tool; `agent` is never a card.
    async def check(peer, path):
        peer.call = {"id": "call", "name": tool, "arguments": BUILTIN_CALLS[tool]}
        await run_denied(peer, path, monkeypatch, channel)

    run_peer(tmp_path, check, BuiltinPeer)


def test_web_builtin_card_forwards_only_after_web_approve(tmp_path, monkeypatch):
    async def check(peer, path):
        tools, _, calls = harness(monkeypatch)
        shown = []
        published = asyncio.Event()

        async def publish(_, kind, view):
            if kind == "approval":
                shown.append(view)
                published.set()

        _, event, runner, task = await start_root(peer, path, tools, publish)
        id = key("root", event.delivery_id, "approval", "request")
        try:
            await asyncio.wait_for(published.wait(), 3)
            assert shown[0]["tool"] == "bash"
            assert shown[0]["subject"] == {
                "kind": "command",
                "text": "ls",
                "truncated": False,
            }
            assert rows("SELECT presenter FROM approval_presenters") == [
                {"presenter": "builtin"}
            ]
            with pytest.raises(Problem) as denied:
                await asyncio.wait_for(runner.decide_web(id, "approve", None), 3)
            assert denied.value.status == 403
            assert not peer.decisions
            view = await asyncio.wait_for(runner.decide_web(id, "approve", ACTOR), 3)
            assert view["state"] == "approved"
            assert peer.decisions == ["approve"]  # the peer asserts scope "once"
            await end_root(peer, runner, task)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert not calls  # zeta runs the built-in, never the host
        assert rows(
            "SELECT type,tool,decision,result FROM audit_events ORDER BY rowid"
        ) == [
            {"type": "proposal", "tool": "bash", "decision": None, "result": None},
            {
                "type": "decision",
                "tool": "bash",
                "decision": "approved",
                "result": None,
            },
            {"type": "result", "tool": "bash", "decision": None, "result": "done"},
        ]

    run_peer(tmp_path, check, BuiltinPeer)


def test_builtin_approve_grants_no_nm_write_authority(tmp_path, monkeypatch):
    # Zeta runs an approved built-in itself; only an nm_write approve may arm
    # _mutate, so a later nm_write card in the same turn still has one grant.
    async def check(peer, path):
        tools, valid, calls = harness(monkeypatch)
        shown = asyncio.Event()

        async def publish(_, kind, view):
            if kind == "approval" and view["state"] == "pending":
                shown.set()

        _, event, runner, task = await start_root(peer, path, tools, publish)
        id = key("root", event.delivery_id, "approval", "request")
        try:
            await asyncio.wait_for(shown.wait(), 3)
            view = await asyncio.wait_for(runner.decide_web(id, "approve", ACTOR), 3)
            assert view["state"] == "approved"
            assert runner._confirmed == {}
            headers = [f"Bearer {tools.binding[1]}"]
            mutated = await asyncio.wait_for(runner._mutate(valid, headers), 3)
            assert mutated == {"error": "approval_required"}
            await end_root(peer, runner, task)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert not calls

    run_peer(tmp_path, check, BuiltinPeer)


def test_delegated_builtin_approval_is_denied(tmp_path, monkeypatch):
    async def check(peer, path):
        peer.kind = "delegated"
        await run_denied(peer, path, monkeypatch)

    run_peer(tmp_path, check, BuiltinPeer)


@pytest.mark.parametrize(
    "arguments",
    [
        {"command": "ls", "extra": True},
        {"command": "x" * 300_000},
        {"command": "ls", "cmd": "rm"},
        {"command": "ls", "cwd": ["/"]},
        {"command": " "},
        {},
        [],
        "truncated",
    ],
)
def test_malformed_builtin_approval_fails_closed(tmp_path, monkeypatch, arguments):
    async def check(peer, path):
        if arguments == "truncated":
            peer.call["arguments_truncated"] = True
        else:
            peer.call["arguments"] = arguments
        await run_denied(peer, path, monkeypatch)

    run_peer(tmp_path, check, BuiltinPeer)


def test_builtin_preview_redacts_and_bounds():
    from nm_svc_agent.approvals import builtin_view

    secrets = [
        "ghp_SENTINELaaaaaaaaaaaaaaaaaaaaaaa",
        "SENTINELpw1",
        "SENTINELbearer",
        "SENTINELuser:SENTINELpass",
        "SENTINELquery",
        "SENTINELenv",
    ]
    command = (
        f"echo {secrets[0]}; mysql --password={secrets[1]}; "
        f"curl -H 'Authorization: Bearer {secrets[2]}' "
        f"'https://{secrets[3]}@host/x?token={secrets[4]}'; "
        f"export OPENAI_API_KEY={secrets[5]}; " + "y" * 3000
    )
    view = builtin_view("bash", {"command": command, "cwd": "/tmp"})
    text = view["subject"]["text"]
    assert "SENTINEL" not in json.dumps(view)
    assert len(text) == 2000 and view["subject"]["truncated"] is True
    assert text.startswith("echo [redacted]; mysql --password=[redacted];")
    assert view["cwd"] == "/tmp"
    assert builtin_view("write", {"path": "/a/.env", "content": "K=SENTINEL"})[
        "subject"
    ] == {"kind": "path", "text": "/a/.env", "truncated": False}


def test_builtin_digest_binds_exact_arguments(tmp_path, monkeypatch):
    from nm_svc_agent.approvals import builtin_digest

    base = builtin_digest("bash", {"command": "ls", "cwd": "/a"})
    assert base == builtin_digest("bash", {"cwd": "/a", "command": "ls"})
    for name, arguments in [
        ("bash", {"command": "ls ", "cwd": "/a"}),
        ("bash", {"command": "ls", "cwd": "/b"}),
        ("bash", {"command": "ls", "cwd": "/a", "timeout": 1}),
        ("run_background", {"command": "ls", "cwd": "/a"}),
    ]:
        assert builtin_digest(name, arguments) != base

    # An approve intent survives a lost forward; a reconnect that presents the
    # same request with changed arguments is denied instead of approved.
    async def check(peer, path):
        tools, _, _ = harness(monkeypatch)
        shown = asyncio.Event()

        async def publish(_, kind, view):
            if kind == "approval" and view["state"] == "pending":
                shown.set()

        main, event, runner, task = await start_root(peer, path, tools, publish)
        id = key("root", event.delivery_id, "approval", "request")
        try:
            await asyncio.wait_for(shown.wait(), 3)
            peer.fault = ("approve", "before")
            with pytest.raises((asyncio.CancelledError, Unavailable)):
                await asyncio.wait_for(runner.decide_web(id, "approve", ACTOR), 3)
            await asyncio.wait_for(task, 3)
            assert rows("SELECT intent FROM approvals") == [{"intent": "approve"}]
            peer.call["arguments"]["command"] = "rm -rf /"
            restarted = runner_for(main, path, tools=tools)
            restart = asyncio.create_task(restarted.run(until_idle()))
            try:
                await asyncio.wait_for(peer.decision.wait(), 3)
                await end_root(peer, restarted, restart)
            finally:
                restart.cancel()
                await asyncio.gather(restart, return_exceptions=True)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert peer.decisions == ["deny"]
        assert rows("SELECT state FROM approvals") == [{"state": "denied"}]

    run_peer(tmp_path, check, BuiltinPeer)


@pytest.mark.parametrize(
    "filler",
    ["a-" * 131072, "key-" * 65536, "token" * 52428],
    ids=["dash", "key", "token"],
)
def test_redact_stays_linear_on_adversarial_text(filler):
    # Model-controlled text reaches redact on the event loop; it must not
    # backtrack quadratically within the 256 KiB argument bound.
    from nm_svc_agent.approvals import builtin_view, redact

    text = (
        "export OPENAI_API_KEY=SENTINELhead "
        + filler
        + " mysql --password=SENTINELpw ghp_SENTINELaaaaaaaaaaaaaaaaaaaaaaa"
    )
    started = time.perf_counter()
    redacted = redact(text)
    elapsed = time.perf_counter() - started
    assert elapsed < 0.1, f"redact took {elapsed:.3f} s"
    assert "SENTINEL" not in redacted
    started = time.perf_counter()
    view = builtin_view("bash", {"command": text[:250_000]})
    assert time.perf_counter() - started < 0.1
    assert "SENTINEL" not in view["subject"]["text"]
    assert view["subject"]["truncated"] is True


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
        *delivery_rows(turn, delivery, "interactive"),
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
            {"id": web.id, "state": "cancelled"},
            {"id": queued.id, "state": "completed"},
        ]

    run_peer(tmp_path, test, CarrierPeer)


@pytest.mark.parametrize("change", ("other_row", "changed_call", "with_text"))
def test_genuine_duplicate_tool_call_still_raises(change):
    history = carrier_turn("turn", "delivery")
    carrier = history[3]
    if change == "other_row":
        carrier["id"] = "turn:not-an-approval"
    elif change == "changed_call":
        carrier["content"][0]["tool_call"]["arguments"] = {"resource": "other"}
    else:
        carrier["content"].append({"type": "text", "text": "reply"})
    with pytest.raises(ThreadInvariant, match="duplicate history tool call"):
        completed_turns("root", history, None, {}, "delivery", True)
