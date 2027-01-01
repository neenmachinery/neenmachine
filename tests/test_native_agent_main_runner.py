"""Fault injection against a dormant runner and a private Unix-socket peer."""

import asyncio
import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from functools import partial
from threading import Event
from uuid import uuid4

import pytest
from nm_core.agent import FEATURES, MAIN_FEATURES
from nm_core.db import connect
from nm_svc_agent import main_thread, zeta_client
from nm_svc_agent.context import ContextError
from nm_svc_agent.conversations import key
from nm_svc_agent.main_thread import MainThread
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
    budget_snapshot,
    inbound,
    rows,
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
        self.relay_senders = []  # zeta's default for a new root
        self.relay_warning = None
        self.budget = None  # the resume projection of a legacy budget
        self.budget_ops = {}  # operation_id -> committed result
        self.calls = []
        self.delivered = set()
        self.version = "1.2"
        self.extra_features = list(MAIN_FEATURES)
        self.operations = {}
        self.create_duplicates = []
        self.streams = 0
        self.stream_seq = 0
        self.fault = None
        self.fault_hit = asyncio.Event()
        self.release = asyncio.Event()
        self.send_hit = asyncio.Event()
        self.steer_hit = asyncio.Event()
        self.clear_hit = asyncio.Event()
        self.clear_counts = []
        self.abort_hit = asyncio.Event()
        self.subscribed = asyncio.Event()
        self.auto_abort_live = False
        self.on_send = None
        self.texts = True  # a sent text turn's model calls message()
        self.clients = 0
        self.closed = asyncio.Event()
        self.closed.set()
        self.hold_turn = False
        self.running_turn = False
        self.hold_on_send = False
        self.turn_owners = set()
        self.current_turn_id = None
        self.delivery_states = {}  # delivery_id -> "queued" | "delivered" | "dropped"
        self.evicted_outcomes = {}  # delivery_id -> "queued" | "delivered" | "dropped"
        self.queued_steers = []  # ordered (delivery_id, text)
        self.steer_texts = {}  # delivery_id -> text
        self.steer_refuse = None  # optional (code, message) error for next steer
        self.on_steer = None
        self.on_clear_steering = None
        self.on_abort = None
        self.aborted_deliveries = []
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
                if method == "session_history_and_subscribe" and "result" in result:
                    self.writer = writer
                await self.write(
                    writer, {"jsonrpc": "2.0", "id": frame["id"], **result}
                )
                if (
                    method == "abort"
                    and self.auto_abort_live
                    and result.get("result", {}).get("aborted") is True
                ):
                    await self.push_live("turn_aborted")
                if method == "session_history_and_subscribe" and self.hold_turn:
                    self.hold_turn = False
                    await self.push_live("agent_end")
        finally:
            writer.close()
            self.clients -= 1
            if not self.clients:
                self.closed.set()
            await writer.wait_closed()

    async def push_live(self, event, **fields):
        self.stream_seq += 1
        await self.write(
            self.writer,
            {
                "jsonrpc": "2.0",
                "method": "event",
                "params": {
                    "event": event,
                    "seq": self.stream_seq,
                    "session_id": "root",
                    "stream_id": f"stream-{self.streams}",
                    **fields,
                },
            },
        )

    async def live_terminal(self, event="agent_end"):
        await self.push_live(event)

    def apply(self, method, params):
        match method:
            case "model_catalog":
                result = {
                    "models": ["gpt-5.6-luna"],
                    "providers": {"gpt-5.6-luna": "codex"},
                }
            case "session_settings":
                assert params == {"session_id": "root"}
                result = {
                    "model": "gpt-5.6-luna",
                    "approval_mode": self.approval_mode,
                    "plan_mode": False,
                    "relay_assignment_senders": self.relay_senders,
                }
            case "set_settings" if "relay_assignment_senders" in params:
                senders = params["relay_assignment_senders"]
                assert params.keys() == {"session_id", "relay_assignment_senders"}
                if self.running_turn:
                    return {"error": {"code": -32004, "message": "busy"}}
                if any(s.count("/") != 2 for s in senders):
                    return {"error": {"code": -32602, "message": "invalid"}}
                self.relay_senders = sorted(senders)
                result = {
                    "model": "gpt-5.6-luna",
                    "approval_mode": self.approval_mode,
                    "relay_assignment_senders": self.relay_senders,
                }
                if self.relay_warning:
                    result["warning"] = self.relay_warning
            case "session_tree_budget_set":
                assert params.keys() == {"session_id", "operation_id", "budget"}
                assert params["session_id"] == "root" and params["budget"] is None
                if params["operation_id"] in self.budget_ops:
                    result = {
                        **self.budget_ops[params["operation_id"]],
                        "duplicate": True,
                    }
                elif self.budget is None:
                    return {
                        "error": {
                            "code": -32005,
                            "message": "not configured",
                            "data": {"code": "session_tree_budget_not_configured"},
                        }
                    }
                else:
                    result = {
                        "session_id": "root",
                        "duplicate": False,
                        "change_id": "c" * 64,
                        "state": "cleared",
                        "session_tree_budget": {"root_session_id": "root"},
                        "session_tree_budget_window": None,
                    }
                    self.budget_ops[params["operation_id"]] = result
                    self.budget = None
            case "set_settings":
                assert params == {
                    "session_id": "root",
                    "model": "gpt-5.6-luna",
                    "approval_mode": "allow",
                }
                self.approval_mode = params["approval_mode"]
                result = {"model": params["model"], "approval_mode": self.approval_mode}
            case "hello":
                self.negotiated = [f for f in self.optional if f in params["features"]]
                result = {
                    "protocol_version": self.version,
                    "instance_id": "main-peer",
                    "enforce_approvals": self.enforce,
                    "default_approval_mode": "allow",
                    "capabilities": {
                        "features": [
                            *FEATURES,
                            *self.extra_features,
                            *self.negotiated,
                        ],
                        "requests": [],
                    },
                }
            case "mcp_server_list":
                assert params == {"scope": "effective"}
                result = {"data": {"items": self.mcp_servers}}
            case "new_session" | "resume":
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
                result = {
                    "session": {
                        "session_id": "root",
                        "project_id": "p_main",
                        "tool_allow": None,
                        "tool_deny": [],
                    },
                }
                if method == "new_session":
                    result["duplicate"] = self.create_duplicates[-1]
                elif self.budget is not None:
                    result["session_tree_budget_window"] = self.budget
            case "project_init":
                assert set(params) == {"directory"}
                result = {"data": {"project_id": "p_main", "created": False}}
            case "delivery_status":
                assert set(params) == {"delivery_id"}
                did = params["delivery_id"]
                if did in self.evicted_outcomes:
                    result = {
                        "delivery_id": did,
                        "status": "evicted",
                        "outcome": self.evicted_outcomes[did],
                    }
                elif did in self.delivery_states:
                    result = {"delivery_id": did, "status": self.delivery_states[did]}
                elif did in self.delivered:
                    result = {"delivery_id": did, "status": "delivered"}
                else:
                    result = {"delivery_id": did, "status": "unknown"}
            case "steer":
                if "host_context" in params or set(params) != {
                    "session_id",
                    "delivery_id",
                    "text",
                }:
                    return {
                        "error": {"code": -32602, "message": "invalid steer params"}
                    }
                assert params["session_id"] == "root"
                did = params["delivery_id"]
                self.steer_hit.set()
                if self.on_steer:
                    self.on_steer(params)
                if self.steer_refuse is not None:
                    code, message = self.steer_refuse
                    self.steer_refuse = None
                    return {"error": {"code": code, "message": message}}
                if did in self.evicted_outcomes:
                    return {
                        "error": {
                            "code": -32010,
                            "message": "delivery id already used",
                            "data": {"outcome": self.evicted_outcomes[did]},
                        }
                    }
                if did in self.delivery_states:
                    if self.delivery_states[did] == "dropped":
                        result = {
                            "accepted": False,
                            "duplicate": True,
                            "status": "dropped",
                        }
                    elif did in self.delivered:
                        result = {
                            "accepted": True,
                            "session_id": "root",
                            "duplicate": True,
                        }
                    else:
                        result = {"accepted": True, "duplicate": True}
                elif did in self.delivered:
                    result = {
                        "accepted": True,
                        "session_id": "root",
                        "duplicate": True,
                    }
                else:
                    if not self.running_turn:
                        return {
                            "error": {
                                "code": -32005,
                                "message": "no turn is running",
                            }
                        }
                    self.delivery_states[did] = "queued"
                    self.steer_texts[did] = params["text"]
                    self.queued_steers.append((did, params["text"]))
                    result = {"accepted": True}
            case "clear_steering":
                if params != {}:
                    return {
                        "error": {
                            "code": -32602,
                            "message": "clear_steering takes no params",
                        }
                    }
                self.clear_hit.set()
                if self.on_clear_steering:
                    self.on_clear_steering()
                cleared = 0
                for did, text in list(self.queued_steers):
                    if self.delivery_states.get(did) == "queued":
                        self.steer_texts.setdefault(did, text)
                        self.drop_steer(did, reason="clear")
                        cleared += 1
                self.clear_counts.append(cleared)
                result = {"cleared": cleared}
            case "abort":
                expected = params.get("expected_delivery_id")
                if expected is not None and ABORT_EXPECTED not in self.negotiated:
                    return {"error": {"code": -32602, "message": "invalid params"}}
                if params != {"scope": "foreground"} | (
                    {"expected_delivery_id": expected} if expected is not None else {}
                ):
                    return {"error": {"code": -32602, "message": "invalid params"}}
                self.abort_hit.set()
                if not self.running_turn:
                    result = {"aborted": False, "skipped": "no_turn"}
                elif expected is not None and expected not in self.turn_owners:
                    result = {"aborted": False, "skipped": "other_turn"}
                else:
                    self.aborted_deliveries.append(expected)
                    if self.on_abort:
                        self.on_abort(expected)
                    else:
                        turn_id = self.current_turn_id or f"aborted-{expected or 'fg'}"
                        self.finish_turn(turn_id, reason="user_stop")
                    result = {"aborted": True}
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
                delivery = params["delivery_id"]
                assert params["session_id"] == "root"
                if delivery in self.evicted_outcomes:
                    return {
                        "error": {
                            "code": -32010,
                            "message": "delivery id already used",
                            "data": {"outcome": self.evicted_outcomes[delivery]},
                        }
                    }
                if self.delivery_states.get(delivery) == "dropped":
                    return {
                        "result": {
                            "accepted": False,
                            "duplicate": True,
                            "status": "dropped",
                        }
                    }
                self.envelopes.append(envelope)
                assert delivery not in self.delivered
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
                self.delivery_states[delivery] = "delivered"
                self.sends.append(delivery)
                turn = f"delivery-{delivery}"
                if self.texts and envelope["data"]["channel"] == "imessage":
                    texted(params["text"], envelope["data"]["event_id"])
                if self.hold_on_send:
                    self.running_turn = True
                    self.turn_owners = {delivery}
                    self.current_turn_id = turn
                    self.history.extend(delivery_rows(turn, delivery))
                else:
                    self.history.extend(
                        [
                            *delivery_rows(turn, delivery),
                            main_reply(turn, params["text"]),
                            main_end(turn),
                        ]
                    )
                self.send_hit.set()
                result = {"accepted": True, "session_id": "root"}
            case "session_history_and_subscribe" | "session_history":
                end = (
                    len(self.history)
                    if method.endswith("subscribe")
                    else params["before"]
                )
                snapshot_end = len(self.history)
                if method == "session_history":
                    # Appends do not invalidate pages from the joined history prefix.
                    snapshot_end = params["history_validator"]["end"]
                    assert 0 <= end <= snapshot_end <= len(self.history)
                validator = {
                    "end": snapshot_end,
                    "entry_id": self.history[snapshot_end - 1]["id"]
                    if snapshot_end
                    else None,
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
                    self.stream_seq = 0
                    self.subscribed.set()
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
            case _:
                raise AssertionError(f"unexpected RPC {method}")
        return {"result": result}

    def deliver_steer_in_turn(self, delivery_id: str) -> None:
        """Deliver a queued steer inside the currently running provider turn."""
        assert self.running_turn
        assert self.delivery_states.get(delivery_id) == "queued"
        text = self.steer_texts.get(delivery_id, "steered")
        self.delivery_states[delivery_id] = "delivered"
        self.queued_steers = [
            (did, t) for did, t in self.queued_steers if did != delivery_id
        ]
        content = [{"type": "text", "text": text}]
        self.history.extend(
            [
                {
                    "id": f"in-{delivery_id}",
                    "role": "user",
                    "delivery_id": delivery_id,
                    "content": content,
                },
                {
                    "id": f"steer-{delivery_id}",
                    "role": "system",
                    "event": "delivery_status",
                    "delivery_id": delivery_id,
                    "method": "steer",
                    "status": "delivered",
                    "content": content,
                },
            ]
        )

    def drop_steer(
        self, delivery_id: str, *, reason: str = "turn_end", evicted: bool = False
    ) -> None:
        """Transition a steer to protocol-dropped (optionally evicted)."""
        self.queued_steers = [
            (did, t) for did, t in self.queued_steers if did != delivery_id
        ]
        if evicted:
            self.delivery_states.pop(delivery_id, None)
            self.evicted_outcomes[delivery_id] = "dropped"
        else:
            self.delivery_states[delivery_id] = "dropped"
        self.history.append(
            {
                "id": f"steer-drop-{delivery_id}",
                "role": "system",
                "event": "delivery_status",
                "delivery_id": delivery_id,
                "method": "steer",
                "status": "dropped",
                "reason": reason,
                "content": [
                    {"type": "text", "text": self.steer_texts.get(delivery_id, "")}
                ],
            }
        )

    def finish_turn(
        self,
        turn_id: str,
        *,
        reason: str = "completed",
        rows_before_end=(),
    ) -> None:
        """Append turn rows and served_turn_end, leaving the session idle."""
        self.history.extend(rows_before_end)
        self.history.append(
            {
                "id": f"end-{turn_id}",
                "role": "system",
                "event": "served_turn_end",
                "data": {"turn_id": turn_id, "reason": reason},
            }
        )
        self.running_turn = False
        self.turn_owners = set()
        self.current_turn_id = None

    def start_successor(
        self,
        turn_id: str,
        steer_ids=None,
        *,
        include_turn_start: bool = True,
    ) -> tuple[str, ...]:
        """Start a steer-owned successor provider turn from unread queued steers."""
        assert not self.running_turn
        if steer_ids is None:
            selected = [
                did
                for did, _ in self.queued_steers
                if self.delivery_states.get(did) == "queued"
            ]
        else:
            selected = list(steer_ids)
        assert selected, "start_successor requires at least one queued steer"
        self.running_turn = True
        self.turn_owners = set(selected)
        self.current_turn_id = turn_id
        if include_turn_start:
            self.history.append(
                {
                    "id": f"start-{turn_id}",
                    "role": "system",
                    "event": "turn_start",
                    "data": {"turn": 2, "turn_id": turn_id, "cause": None},
                }
            )
        for did in selected:
            assert self.delivery_states.get(did) == "queued"
            text = self.steer_texts.get(did, "steered")
            self.delivery_states[did] = "delivered"
            self.queued_steers = [
                (q_id, t) for q_id, t in self.queued_steers if q_id != did
            ]
            content = [{"type": "text", "text": text}]
            self.history.extend(
                [
                    {
                        "id": f"in-{did}",
                        "role": "user",
                        "delivery_id": did,
                        "content": content,
                    },
                    {
                        "id": f"steer-{did}",
                        "role": "system",
                        "event": "delivery_status",
                        "delivery_id": did,
                        "method": "steer",
                        "status": "delivered",
                        "content": content,
                    },
                ]
            )
        return tuple(selected)


def texted(text, event_id):
    """What the agent's message() call in a text turn commits (the fake peer's
    model always answers a text that way)."""
    with closing(connect("agent")) as db:
        db.execute(
            """INSERT INTO main_thread_messages(id,text,event_id,created_at)
            VALUES (?,?,?,?)""",
            (uuid4().hex, text, event_id, f"2026-01-01T00:00:{len(text):02}"),
        )
        db.commit()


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


def main_wake(turn, *, count=1, start=True):
    """A wake turn as zeta writes it: its start, notification cards, staged
    context, one reply, and its terminal."""
    cause = [
        {"kind": "task_exited", "notification_id": f"{turn}-{i}"} for i in range(count)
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


@pytest.mark.parametrize(
    "gate",
    [
        *MAIN_FEATURES,
        "features-missing",
        "features-malformed",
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
                elif gate == "storage-epoch":  # a home below the budget set's epoch
                    caps["features"].remove("session_tree_budget_set_v1")
                    info["storage_upgrade"] = {
                        "home_epoch": 22,
                        "target_epoch": 23,
                        "unavailable_features": ["session_tree_budget_set_v1"],
                        "command": "zeta storage-format advance",
                    }
                elif gate.endswith("-missing"):
                    caps.pop(gate.split("-")[0])
                elif gate.endswith("-malformed"):
                    caps[gate.split("-")[0]] = [None]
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
        advance = "storage-format advance for required features" in caplog.text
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
        assert len(rows("SELECT id FROM messages")) == 6  # with the texted row
        out = await main.next_outbound("imessage")
        # A message has no event and no chat: the adapter addresses it.
        assert (out.event_id, out.external_thread, out.payload) == (
            None,
            None,
            "input first",
        )
        assert await main.next_outbound("web") is None  # D5: web has no outbox
        assert not await main.ack_outbound("web", out.id)
        assert await main.ack_outbound("imessage", out.id)
        snapshot = rows("SELECT * FROM main_thread_messages ORDER BY id")
        await runner.run(until_idle())
        await assert_runner_closed(peer, runner)
        assert await main.next_outbound("imessage") is None
        assert rows("SELECT * FROM main_thread_messages ORDER BY id") == snapshot
        assert len(rows("SELECT id FROM messages")) == 6
        assert not rows("SELECT * FROM audit_events")

    run_peer(tmp_path, test, MainPeer)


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


def completion_row(id, category, *, board_only=True, child=None, **extra):
    data = {
        "kind": "agent_completion",
        "child_instance_id": child or f"child-{id}",
        "status": "completed",
        "report_status": "done",
        "summary": "the  report\nsummary",
        "child_category": category,
        **extra,
    }
    if board_only:
        data["child_disposition"] = "board_only"
    return {"id": id, "role": "system", "content": [], "notification": data}


@pytest.mark.parametrize("case", ["direct", "display_only"])
def test_board_only_child_completion_queues_one_host_event(tmp_path, case):
    """zeta epoch 34 stops waking the root for a finished child: the host
    queues one `child_completed` event per child, once across live, replay,
    restart, and a second row for the same child; canceled and self-waking
    completions get none, and a display-only mirror of a nested child's
    completion (not the root's child) gets none."""
    mirror = {"display_only": True} if case == "display_only" else {}

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        peer.history.extend(
            [
                completion_row("c1", "completed", **mirror),
                completion_row("c1b", "completed", child="child-c1", **mirror),
                completion_row("c2", "canceled"),
                completion_row("c3", "failed", board_only=False),
            ]
        )
        for _ in range(3):  # the first attach, then two restarts
            await runner_for(main, path).run(until_idle())
        events = rows(
            """SELECT external_message_id,context FROM main_thread_events
               WHERE channel='host'"""
        )
        if case == "display_only":
            assert events == []
            assert peer.sends == []
            return
        assert [e["external_message_id"] for e in events] == [
            "child_completed:child-c1"
        ]
        assert json.loads(events[0]["context"]) == {
            "kind": "child_completed",
            "payload": {
                "child_instance_id": "child-c1",
                "status": "completed",
                "report_status": "done",
                "summary": "the report summary",
            },
        }
        assert len(peer.sends) == 1

    run_peer(tmp_path, test, MainPeer)


SENDER_A = "machine-a/p_aaaa/alpha"
SENDER_B = "machine-b/p_bbbb/beta"


@pytest.mark.parametrize("case", ["set", "busy", "equal", "empty", "node", "bad-node"])
def test_relay_senders_are_the_exact_configured_set(
    tmp_path, monkeypatch, caplog, case
):
    """The root trusts exactly the configured senders: trimmed, deduped, and
    sorted, set while idle before the first send; an equal set costs no call.
    The relay node address is never trusted, even when configured as a sender:
    a stored one is removed by the normal replace (one-way trust)."""
    raw = {
        "set": f" {SENDER_B} ,{SENDER_A},{SENDER_B},",
        "busy": SENDER_A,
        "equal": SENDER_A,
        "empty": "",
        "node": f"{SENDER_A},{SENDER_B}",
        "bad-node": f"{SENDER_A},{SENDER_B}",
    }[case]
    monkeypatch.setenv(zeta_client.RELAY_SENDERS_ENV, raw)
    if case == "node":
        monkeypatch.setenv("NM_AGENT_NODES", f" personal={SENDER_B} ")
    elif case == "bad-node":  # malformed: dispatch stays dormant, trust too
        monkeypatch.setenv("NM_AGENT_NODES", f"personal={SENDER_B},")
    else:
        monkeypatch.delenv("NM_AGENT_NODES", raising=False)

    class SendersPeer(MainPeer):
        def apply(self, method, params):
            if (
                method == "set_settings"
                and "relay_assignment_senders" in params
                and case == "busy"
                and self.busy
            ):
                self.busy = False  # a notification turn won the idle race
                return {"error": {"code": -32004, "message": "busy"}}
            return super().apply(method, params)

    def setters(peer):
        return [
            p["relay_assignment_senders"]
            for m, p in peer.calls
            if m == "set_settings" and "relay_assignment_senders" in p
        ]

    async def test(peer, path):
        peer.busy = True
        peer.relay_senders = {
            "equal": [SENDER_A],
            "empty": [SENDER_B],  # an earlier configuration
            "node": [SENDER_A, SENDER_B],  # the node trusted by mistake
            "bad-node": [SENDER_A, SENDER_B],
        }.get(case, [])
        peer.relay_warning = "legacy relay assignment trust was revoked"
        main = await MainThread.open()
        queued = await main.enqueue(inbound("first"))
        runner = runner_for(main, path)
        await runner.run(until_idle())
        assert peer.sends == [queued.delivery_id]
        methods = [method for method, _ in peer.calls]
        wanted = {
            "set": [SENDER_A, SENDER_B],
            "busy": [SENDER_A],
            "empty": [],
        }.get(case)
        if case == "equal":
            assert setters(peer) == []
        elif case in ("node", "bad-node"):
            assert setters(peer) == [[], [SENDER_A]], "cleared, then without node"
        else:
            assert setters(peer) == [wanted] * (2 if case == "busy" else 1)
            first = next(
                i
                for i, (m, p) in enumerate(peer.calls)
                if m == "set_settings" and "relay_assignment_senders" in p
            )
            assert first < methods.index("send"), "set before the first send"
        assert peer.relay_senders == {
            "set": [SENDER_A, SENDER_B],
            "empty": [],
        }.get(case, [SENDER_A])
        if case in ("node", "bad-node"):
            assert "relay node address is never trusted" in caplog.text
        assert SENDER_B not in caplog.text and "machine-b" not in caplog.text
        status = runner.connection_status()["relay_senders"]
        assert status == {
            "configured": {"set": 2, "empty": 0, "node": 2, "bad-node": 2}.get(case, 1),
            "state": "set",
        }
        peer.calls.clear()
        await runner_for(main, path).run(until_idle())
        assert "resume" in [m for m, _ in peer.calls]
        assert setters(peer) == [], "an equal set costs no call on resume"

    run_peer(tmp_path, test, SendersPeer)


@pytest.mark.parametrize("case", ["invalid", "failed"])
def test_relay_senders_fail_closed(tmp_path, monkeypatch, caplog, case):
    """A refused or failed set after an accepted one leaves no sender trusted;
    the next attachment tries the configured set once more, with no loop."""

    class FailingPeer(MainPeer):
        def apply(self, method, params):
            senders = params.get("relay_assignment_senders")
            if method == "set_settings" and senders == [SENDER_B]:
                return {"error": {"code": -32603, "message": "internal"}}
            return super().apply(method, params)

    def setters(peer):
        return [
            p["relay_assignment_senders"]
            for m, p in peer.calls
            if m == "set_settings" and "relay_assignment_senders" in p
        ]

    async def test(peer, path):
        main = await MainThread.open()
        monkeypatch.setenv(zeta_client.RELAY_SENDERS_ENV, SENDER_A)
        await open_root(peer, path, main)
        assert peer.relay_senders == [SENDER_A]
        configured = {"invalid": "not-an-address", "failed": SENDER_B}[case]
        monkeypatch.setenv(zeta_client.RELAY_SENDERS_ENV, configured)
        for attempt in range(2):
            peer.calls.clear()
            runner = runner_for(main, path)
            queued = await main.enqueue(inbound(f"work {attempt}"))
            await runner.run(until_idle())
            assert peer.relay_senders == [], "a refused set trusts no sender"
            assert runner.connection_status()["relay_senders"] == {
                "configured": 1,
                "state": "refused",
            }
            assert setters(peer) == ([[]] if attempt == 0 else []) + [[configured]]
            if case == "invalid":
                assert peer.sends[-1] == queued.delivery_id
            else:
                assert (await main.checkpoint())["block"] is not None
        assert "main thread relay senders refused" in caplog.text
        assert SENDER_B not in caplog.text and "not-an-address" not in caplog.text

    run_peer(tmp_path, test, FailingPeer)


@pytest.mark.parametrize("fault", ["busy", "failed", "disconnect"])
def test_relay_senders_change_never_keeps_the_old_set(tmp_path, monkeypatch, fault):
    """A change away from a trusted set clears it first: when the set of the
    new senders is interrupted, zeta trusts no sender, never the old set."""

    class InterruptedPeer(MainPeer):
        def __init__(self):
            super().__init__()
            self.trusted = []  # zeta's set after each relay senders call
            self.interrupt = False

        def apply(self, method, params):
            senders = params.get("relay_assignment_senders")
            if method == "set_settings" and senders == [SENDER_B] and self.interrupt:
                self.interrupt = False
                self.trusted.append(self.relay_senders)
                if fault == "busy":
                    return {"error": {"code": -32004, "message": "busy"}}
                return {"error": {"code": -32603, "message": "internal"}}
            result = super().apply(method, params)
            if method == "set_settings" and senders is not None:
                self.trusted.append(self.relay_senders)
                if senders == [] and fault == "disconnect" and self.interrupt:
                    self.interrupt = False
                    self.fault = ("set_settings", "before")
            return result

    async def test(peer, path):
        main = await MainThread.open()
        monkeypatch.setenv(zeta_client.RELAY_SENDERS_ENV, SENDER_A)
        await open_root(peer, path, main)
        assert peer.relay_senders == [SENDER_A]
        monkeypatch.setenv(zeta_client.RELAY_SENDERS_ENV, SENDER_B)
        peer.trusted.clear()
        peer.interrupt = True
        runner = runner_for(main, path)
        await main.enqueue(inbound("work"))
        await runner.run(until_idle())
        assert peer.trusted, "the change started"
        assert peer.trusted[0] == [], "the old set is cleared first"
        assert [SENDER_A] not in peer.trusted, "zeta never holds the old set"
        assert peer.relay_senders in ([], [SENDER_B])
        if fault == "failed":
            assert peer.relay_senders == []
            assert runner.connection_status()["relay_senders"]["state"] == "refused"

    run_peer(tmp_path, test, InterruptedPeer)


def budget_calls(peer):
    return [p["operation_id"] for m, p in peer.calls if m == "session_tree_budget_set"]


def test_budget_clear_is_once_per_root_with_one_stored_id(tmp_path):
    """A resumed root with a legacy budget is cleared once; a lost call is
    retried with the stored id, and a cleared root costs no call."""

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        assert budget_calls(peer) == []
        peer.budget = budget_snapshot(10)
        peer.fault = ("session_tree_budget_set", "before")  # never reaches zeta
        runner = runner_for(main, path)
        await runner.run(until_idle())
        assert (await main.checkpoint())["block"] is not None
        first = budget_calls(peer)
        assert len(first) == 1
        stored = rows("SELECT operation_id, cleared_at FROM main_thread_budget_clears")
        assert stored == [{"operation_id": first[0], "cleared_at": None}]
        peer.calls.clear()
        runner = runner_for(main, path)
        queued = await main.enqueue(inbound("after"))
        await runner.run(until_idle())
        assert budget_calls(peer) == first, "the retry reuses the stored id"
        assert peer.budget is None and runner.budget == "cleared"
        assert peer.sends[-1] == queued.delivery_id
        assert rows("SELECT cleared_at FROM main_thread_budget_clears")[0]["cleared_at"]
        peer.calls.clear()
        runner = runner_for(main, path)
        await runner.run(until_idle())
        assert budget_calls(peer) == [] and runner.budget == "cleared"

    run_peer(tmp_path, test, MainPeer)


def test_budget_clear_retry_after_a_lost_reply_is_a_duplicate(tmp_path):
    """zeta committed the clear but the reply was lost: the retry with the same
    id gets duplicate true, and no second id is made."""

    class StickyPeer(MainPeer):
        def apply(self, method, params):
            snapshot = self.budget
            result = super().apply(method, params)
            if method == "session_tree_budget_set" and self.sticky:
                self.budget = snapshot  # the resume still shows it (lost reply)
            return result

    async def test(peer, path):
        peer.sticky = True
        main = await MainThread.open()
        await open_root(peer, path, main)
        peer.budget = budget_snapshot(10)
        peer.fault = ("session_tree_budget_set", "after")  # applied, reply lost
        await runner_for(main, path).run(until_idle())
        peer.sticky = False
        runner = runner_for(main, path)
        await runner.run(until_idle())
        ids = budget_calls(peer)
        assert len(ids) == 2 and ids[0] == ids[1]
        assert list(peer.budget_ops) == ids[:1]
        assert runner.budget == "cleared"
        assert len(rows("SELECT * FROM main_thread_budget_clears")) == 1

    run_peer(tmp_path, test, StickyPeer)


@pytest.mark.parametrize("case", ["none", "not-configured", "refused"])
def test_budget_clear_outcomes(tmp_path, caplog, case):
    class OutcomePeer(MainPeer):
        def apply(self, method, params):
            if method == "session_tree_budget_set" and case != "none":
                code = {
                    "not-configured": "session_tree_budget_not_configured",
                    "refused": "session_tree_budget_conflict",
                }[case]
                return {
                    "error": {"code": -32005, "message": "x", "data": {"code": code}}
                }
            return super().apply(method, params)

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        if case != "none":
            peer.budget = budget_snapshot(10)
        runner = runner_for(main, path)
        queued = await main.enqueue(inbound("work"))
        await runner.run(until_idle())
        assert peer.sends[-1] == queued.delivery_id, "a failed clear does not block"
        assert (
            runner.budget
            == {
                "none": "none",
                "not-configured": "none",
                "refused": "failed",
            }[case]
        )
        assert len(budget_calls(peer)) == (case != "none")
        cleared = rows("SELECT cleared_at FROM main_thread_budget_clears")
        if case == "none":
            assert cleared == []
        else:
            assert (cleared[0]["cleared_at"] is not None) == (case == "not-configured")
        if case == "refused":
            assert "budget clear refused code=-32005" in caplog.text
            peer.calls.clear()
            await runner_for(main, path).run(until_idle())
            ids = rows("SELECT operation_id FROM main_thread_budget_clears")
            assert budget_calls(peer) == [ids[0]["operation_id"]]

    run_peer(tmp_path, test, OutcomePeer)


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
        assert rows("SELECT event_id,text FROM main_thread_messages ORDER BY seq") == [
            {"event_id": receipts[i].id, "text": f"input {i}"}
            for i in expected
            if i % 2
        ]
        assert not rows("SELECT id FROM main_thread_outbound")
        # Input and reply of each, and the texted row of each text.
        assert len(rows("SELECT id FROM messages")) == 250
        continuations = sum(
            1 for method, _ in peer.calls if method == "session_history"
        )
        assert continuations <= 100

    # Bounded cursor paging keeps 100 turns to at most one continuation page
    # per completed turn instead of replaying from the beginning each turn.
    run_peer(tmp_path, test, MainPeer, hang_guard=120)


@pytest.mark.parametrize("case", ["delivery", "wake"])
@pytest.mark.parametrize("fault", RPC_FAULTS)
def test_main_runner_live_receive_replays_terminal(tmp_path, monkeypatch, case, fault):

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        source = await main.enqueue(
            inbound("source", channel="imessage", route="direct")
        )
        runner = runner_for(main, path)
        if case == "wake":
            await main.cancel(source.id, channel="web", expect="queued")
            terminal_rows = main_wake("wake")
        else:
            await main.claim_next()
            peer.delivered.add(source.delivery_id)
            texted("done", source.id)  # the turn's message() call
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
        # A wake's reply stays on the web transcript: only message() texts.
        assert (out and (out.event_id, out.external_thread, out.payload)) == (
            (None, None, "done") if case == "delivery" else None
        )
        assert await main.next_outbound("web") is None
        assert peer.sends == [queued.delivery_id]
        assert (await main.checkpoint())["block"] is None
        assert not rows("SELECT * FROM main_thread_outbound")
        replies = rows("SELECT id FROM messages WHERE role='assistant'")
        await restarted.run(until_idle())
        await assert_runner_closed(peer, restarted)
        assert rows("SELECT id FROM messages WHERE role='assistant'") == replies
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
        # The message() row commits in the call, before the projection.
        assert len(rows("SELECT id FROM main_thread_messages")) == 1
        # Input, reply, and the texted row.
        assert len(rows("SELECT id FROM messages")) == 3 * committed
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
        assert (await main.next_outbound("imessage")).payload == "input first"
        assert await main.next_outbound("imessage") == prior
        assert await main.next_outbound("web") is None
        assert not rows("SELECT id FROM main_thread_outbound")
        assert len(rows("SELECT id FROM messages")) == 5
        assert (await main.checkpoint())["block"] is None

    run_peer(tmp_path, test, MainPeer)


class StopPeer(MainPeer):
    """Holds each sent turn open; `abort` runs `on_abort`, then turn_aborted."""

    def __init__(self):
        super().__init__()
        self.keep = 2  # rows of a held send: its acceptance and its input
        self.texts = False  # a held turn has called nothing yet
        self.seq = 0
        self.on_abort = None
        self.abort_end = None  # an Event that holds turn_aborted until set
        self.sent = asyncio.Event()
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
                    "payload": "stopped from web" if by == "web" else "stopped",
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
            notice = "stopped from web" if requester == "web" else "stopped"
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
        texted("answer", item.id)  # the turn's message() call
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
            assert outbound() == [], "no stop notice"
            assert rows(
                """SELECT text FROM messages WHERE role='assistant'
                AND state IS NULL ORDER BY rowid"""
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
        texted("answer", item.id)  # the turn's message() call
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
        assert outbound() == [], "no stop notice"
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
        admitted = rows("SELECT * FROM main_thread_receipts")
        big = {"data": {"body": "x" * 16_384}, "label": "big"}
        with pytest.raises(ContextError) as refused:
            await within(main.enqueue(replace(inbound("big", stamp=2), context=big)))
        assert (refused.value.status, refused.value.code) == (413, "context_too_large")
        assert rows("SELECT * FROM main_thread_receipts") == admitted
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


def test_abort_residual_race_cancels_a_wake(tmp_path):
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
        texted("answer", item.id)  # the turn's message() call
        peer.on_abort = lambda: peer.history.extend(
            [*ended_turn(turn, "completed", "answer"), *cancelled, *follow_up]
        )
        for _ in range(2):
            runner = runner_for(await MainThread.open(), path)
            await asyncio.wait_for(runner.run(until_idle()), 10)
            await assert_runner_closed(peer, runner)
            assert aborts(peer) == [{"scope": "foreground"}]
            assert (await main.ended(item.id))["reason"] == "completed"
            assert outbound() == [], "no stop notice"
            # Each wake's reply stays on the web transcript.
            assert [
                r["text"] for r in rows("SELECT text FROM main_thread_messages")
            ] == ["answer"]
            assert rows(
                """SELECT text FROM messages WHERE role='assistant'
                AND state IS NULL ORDER BY rowid"""
            ) == [{"text": "answer"}, {"text": "later"}]

    run_peer(tmp_path, test, StopPeer)


def test_enqueue_does_not_wait_for_the_attaching_runner(tmp_path, monkeypatch):
    async def check(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        runner = runner_for(main, path)
        reached, release, stop, sent = (asyncio.Event() for _ in range(4))
        peer.on_send = lambda _: sent.set()
        call = Client.call

        async def gated(client, method, **params):
            if method == "resume":
                reached.set()
                await within(release.wait())
            return await call(client, method, **params)

        monkeypatch.setattr(Client, "call", gated)
        task = asyncio.create_task(runner.run(stop))
        try:
            await within(reached.wait())
            receipt = await within(runner.enqueue(inbound("during")))
            assert not peer.sends
            release.set()
            await within(sent.wait())
            stop.set()
            await within(task)
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)
        assert peer.sends == [receipt.delivery_id]

    run_peer(tmp_path, check, MainPeer)


def test_new_root_keeps_running_after_old_token_budget(tmp_path):
    class MeteredPeer(MainPeer):
        tokens = 0
        token_limit = None

        def apply(self, method, params):
            if method == "new_session":
                policy = params.get("session_tree_budget_window", {})
                self.token_limit = policy.get("token_limit")
            if method == "send":
                if self.token_limit is not None and self.tokens >= self.token_limit:
                    return {"error": {"code": -32005}}
                self.tokens += 5_100_000
            return super().apply(method, params)

    async def check(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        first = await main.enqueue(inbound("first"))
        await runner_for(main, path).run(until_idle())
        assert peer.tokens == 5_100_000
        second = await main.enqueue(inbound("second"))
        await runner_for(main, path).run(until_idle())
        assert peer.sends == [first.delivery_id, second.delivery_id]
        assert peer.token_limit is None

    run_peer(tmp_path, check, MeteredPeer)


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
        seen = []
        # 1st check: long hold while typing is active (never expires on its own).
        # 2nd check (after local wake, e.g. typing stop): short timer to verify
        #   that `_hold_timer` itself wakes the runner for a recheck.
        # 3rd check (after timer fires): eligible (0), claim occurs once.
        delays = iter([30.0, 0.01, 0.0])
        checked, idle, sent = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def wait_event(event, label):
            try:
                await within(event.wait())
            except TimeoutError as exc:
                raise AssertionError(
                    f"timed out waiting for {label}; seen={seen!r}, sends={peer.sends!r}"
                ) from exc

        def hold(queued):
            seen.append([item["preview"] for item in queued])
            delay = next(delays, 0.0)
            checked.set()
            return delay

        runner = runner_for(main, path, hold=hold)
        wait = runner._wait_while_idle

        async def wait_while_idle(*args):
            idle.set()
            return await wait(*args)

        runner._wait_while_idle = wait_while_idle

        def on_send(_):
            idle.clear()
            sent.set()

        peer.on_send = on_send
        task = asyncio.create_task(runner.run(asyncio.Event()))
        try:
            await wait_event(idle, "runner initial idle")
            assert runner.attached.is_set()
            idle.clear()
            checked.clear()

            receipt = await within(runner.enqueue(inbound("held", channel="imessage")))
            await wait_event(checked, "initial hold check")
            await wait_event(idle, "runner idle while held")

            first_timer = runner._hold_timer
            assert first_timer is not None and not first_timer.cancelled(), (
                "runner should arm a hold timer while the queued iMessage is held"
            )
            assert seen == [["input held"]]
            assert peer.sends == []
            assert await main.active() is None
            assert [
                (item["event_id"], item["state"])
                for item in (await main.queue())["queue"]
            ] == [(receipt.id, "queued")]

            # A local wake (such as a typing-stop recheck) cancels the prior
            # timer and rechecks `hold`; the new short timer then wakes the
            # runner again so the event becomes eligible and is claimed once.
            checked.clear()
            runner.wake.set()
            await wait_event(checked, "local-wake hold recheck")
            assert first_timer.cancelled(), (
                "recheck after local wake should cancel the superseded hold timer"
            )

            await wait_event(sent, "timer-woken claim and send")
            await wait_event(idle, "runner idle after send")
            assert peer.sends == [receipt.delivery_id]
            assert seen == [["input held"]] * 3
            assert await main.active() is None
            assert (await main.queue())["queue"] == []
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)

    run_peer(tmp_path, test, MainPeer, hang_guard=30)


def test_a_held_text_is_sent_with_its_follow_up_as_one_delivery(tmp_path):
    """A7: a follow-up enqueued during the hold ends it and joins the held
    text: one send that shows both texts, and nothing else is sent."""

    async def test(peer, path):
        await open_root(peer, path, await MainThread.open())
        main = await MainThread.open()
        checked, idle, sent = asyncio.Event(), asyncio.Event(), asyncio.Event()

        def hold(queued):
            checked.set()
            return 30 if len(queued) == 1 else 0

        runner = runner_for(main, path, hold=hold)
        wait = runner._wait_while_idle

        async def wait_while_idle(*args):
            idle.set()
            return await wait(*args)

        runner._wait_while_idle = wait_while_idle

        def on_send(_):
            idle.clear()
            sent.set()

        peer.on_send = on_send
        task = asyncio.create_task(runner.run(asyncio.Event()))
        try:
            await within(idle.wait())
            assert runner.attached.is_set()
            idle.clear()
            checked.clear()

            text = partial(inbound, channel="imessage")
            first = await within(runner.enqueue(text("one")))
            await within(checked.wait())
            await within(idle.wait())
            assert peer.sends == []

            second = await within(runner.enqueue(text("two", stamp=1)))
            await within(sent.wait())
            await within(idle.wait())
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
        peer.extra_features.remove("abort_scope")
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
        peer.extra_features.append("abort_scope")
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
            peer.extra_features.remove(
                "abort_scope"
            )  # Publish a durable block with no provider work.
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
                    # Replies never text: only the message() row is "sent".
                    assert not rows("SELECT id FROM main_thread_outbound")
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
            assert (out.event_id, out.payload) == (None, "input first")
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
            peer.extra_features.append("abort_scope")
            await restarted.run(until_idle())
            await assert_runner_closed(peer, restarted)
        else:
            assert await main.next_outbound("imessage") == out
        assert peer.sends == [first.delivery_id, following.delivery_id]
        assert await main.next_outbound("web") is None
        assert not rows("SELECT * FROM audit_events")
        assert len(rows("SELECT id FROM main_thread_messages")) == 1
        assert len(rows("SELECT id FROM messages")) == 5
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
        # Distinct chats stay two independent deliveries across claim join.
        queued = [
            await main.enqueue(
                inbound(str(i), stamp=i, channel="imessage", route=f"chat-{i}")
            )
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
        assert len(rows("SELECT * FROM main_thread_messages")) == 2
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
    "wake-with-start": {"pre": main_wake("w")},
    "wake-direct-ack": {"pre": main_wake("w", start=False)},
    "orphan-then-delivery": {"before": [turn_start("orphan"), card("n-1")]},
    "orphan-then-wake": {"pre": [turn_start("orphan"), *main_wake("w")]},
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
    "crash-then-wake-closed": {"crash": True, "after": main_wake("w")},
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

    def texts():
        return [r["text"] for r in rows("SELECT text FROM main_thread_messages")]

    async def seed(peer, path, main):
        await open_root(peer, path, main)
        peer.shape = row
        peer.history.extend(row.get("pre", []))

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
                """SELECT text FROM messages WHERE role='assistant'
                AND state IS NULL ORDER BY rowid"""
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
            for r in rows(
                """SELECT role FROM messages WHERE role!='user'
                AND state IS NULL ORDER BY rowid"""
            )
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
            texts(),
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
        await seed(peer, path, main)
        channel = row.get("channel", "imessage")
        shaped = await main.enqueue(inbound("shaped", channel=channel))
        later = await main.enqueue(inbound("later", stamp=1))
        first = await replay(peer, path, main)
        events, outbound, sent, checkpoint, sends, terminals, text, tools = first[:8]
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
        # Only the peer's message() call is texted, never a reply or a wake.
        assert sent == (["input shaped"] if channel == "imessage" else [])
        if invalid:
            assert events == [
                {"id": shaped.id, "state": "running"},
                {"id": later.id, "state": "queued"},
            ]
            assert outbound == [] and sends == [shaped.delivery_id]
        else:
            assert events == [
                {"id": shaped.id, "state": "failed" if crash else "completed"},
                {"id": later.id, "state": "completed"},
            ]
            partial = row.get("reply", True)
            # An interrupted text turn sends the host's interrupt notice.
            shaped_out = [notice] if crash and channel == "imessage" else []
            assert outbound == [
                {"event_id": shaped.id, "channel": channel, "payload": payload}
                for payload in shaped_out
            ], "the host's notices only; replies stay on the web transcript"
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


@pytest.mark.parametrize(
    ("channel", "reason"),
    [
        *(("web", r) for r in ("user_stop", "disconnect", "error", "completed")),
        # A silent text turn that completed or failed gets the reminder turn
        # instead (test_native_agent_message); these the model could not act on.
        ("imessage", "user_stop"),
        ("imessage", "disconnect"),
    ],
)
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


def _watch_idle(runner):
    """Return an asyncio.Event set each time `runner` enters _wait_while_idle."""
    idle = asyncio.Event()
    orig = runner._wait_while_idle

    async def wait_while_idle(*args, **kwargs):
        idle.set()
        return await orig(*args, **kwargs)

    runner._wait_while_idle = wait_while_idle
    return idle


def test_imessage_burst_three_texts_one_send_after_latest_deadline(tmp_path):
    """NM-283 S1: three same-chat texts at t=0, 3, 6 hold until t=9, then send
    as one zeta delivery with two joins, three read receipts, zero queued
    notices, and one final fake-Linq reply."""
    from nm_svc_agent.imessage import IMessageAdapter
    from nm_svc_agent.main_service import MainThreadService
    from test_native_agent_imessage import ENV, READ, Clock, FakeLinq, cosmetics

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        main = await MainThread.open()
        service = await MainThreadService.open(main, path)
        linq, clock = FakeLinq(), Clock()
        adapter = IMessageAdapter(
            service, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        service.imessage = adapter
        service.runner._hold = adapter.dispatch_hold
        await adapter.poll()  # establish enable floor
        clock.advance(minutes=1)

        runner = service.runner
        idle = _watch_idle(runner)
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        try:
            await within(runner.attached.wait())
            await within(idle.wait())

            # t=0: first text enters queue; no zeta send yet.
            t0 = clock()
            idle.clear()
            linq.inbound(1, "first", at=t0)
            await adapter.poll()
            await cosmetics(adapter)
            await within(idle.wait())
            assert peer.sends == []

            # t=2: still before first text's t=3 deadline.
            idle.clear()
            clock.advance(seconds=2)
            runner.wake.set()
            await within(idle.wait())
            assert peer.sends == []

            # t=3: second text extends deadline to t=6.
            idle.clear()
            clock.advance(seconds=1)
            t3 = clock()
            linq.inbound(2, "second", at=t3)
            await adapter.poll()
            await cosmetics(adapter)
            await within(idle.wait())
            assert peer.sends == []

            # t=6: third text extends deadline to t=9.
            idle.clear()
            clock.advance(seconds=3)
            t6 = clock()
            linq.inbound(3, "third", at=t6)
            await adapter.poll()
            await cosmetics(adapter)
            await within(idle.wait())
            assert peer.sends == []

            # t=8.5: still before t=9 deadline.
            idle.clear()
            clock.advance(seconds=2.5)
            runner.wake.set()
            await within(idle.wait())
            assert peer.sends == []

            # t=9: deadline reached; one zeta send carries all three texts.
            idle.clear()
            clock.advance(seconds=0.5)
            runner.wake.set()
            await within(idle.wait())

            event_rows = rows(
                "SELECT id, sent_at, delivery_id, state "
                "FROM main_thread_events ORDER BY seq"
            )
            assert len(event_rows) == 3
            head, second, third = event_rows
            assert peer.sends == [head["delivery_id"]]
            send_params = [p for m, p in peer.calls if m == "send"]
            assert len(send_params) == 1
            assert send_params[0]["text"].splitlines() == [
                f"[{head['sent_at']}] first",
                f"[{second['sent_at']}] second",
                f"[{third['sent_at']}] third",
            ]
            assert peer.envelopes[0]["data"]["joined"] == [
                {"event_id": second["id"], "sent_at": second["sent_at"]},
                {"event_id": third["id"], "sent_at": third["sent_at"]},
            ]
            assert rows(
                "SELECT event_id, head_id FROM main_thread_joins ORDER BY rowid"
            ) == [
                {"event_id": second["id"], "head_id": head["id"]},
                {"event_id": third["id"], "head_id": head["id"]},
            ]
            assert [r["state"] for r in event_rows] == ["completed"] * 3
            assert rows(
                "SELECT event_id, reason FROM main_thread_terminals ORDER BY rowid"
            ) == [
                {"event_id": head["id"], "reason": "completed"},
                {"event_id": second["id"], "reason": "completed"},
                {"event_id": third["id"], "reason": "completed"},
            ]
            assert rows("SELECT role, text FROM messages ORDER BY rowid")[:3] == [
                {"role": "user", "text": "first"},
                {"role": "user", "text": "second"},
                {"role": "user", "text": "third"},
            ]
            assert linq.actions == [READ, READ, READ]
            assert linq.texts() == []

            # Drain the turn's message() call: one fake-Linq reply.
            await adapter.drain()
            assert len(linq.posts) == 1
            assert len(linq.texts()) == 1
        finally:
            stop.set()
            await within(task)
        await assert_runner_closed(peer, runner)

    run_peer(tmp_path, test, MainPeer)


def test_imessage_burst_restart_before_claim_is_exactly_once(tmp_path):
    """NM-283 S1: restarting runner and adapter mid-burst (after text 2 of 3)
    recomputes the exact durable deadline from SQLite and delivers all three
    texts in one zeta send with zero loss or duplication."""
    from nm_svc_agent.imessage import IMessageAdapter
    from nm_svc_agent.main_service import MainThreadService
    from test_native_agent_imessage import ENV, READ, Clock, FakeLinq, cosmetics

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        linq, clock = FakeLinq(), Clock()

        # Phase 1: admit texts 1 and 2, then restart before claim.
        main1 = await MainThread.open()
        service1 = await MainThreadService.open(main1, path)
        adapter1 = IMessageAdapter(
            service1, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        service1.imessage = adapter1
        service1.runner._hold = adapter1.dispatch_hold
        await adapter1.poll()
        clock.advance(minutes=1)

        runner1 = service1.runner
        idle1 = _watch_idle(runner1)
        stop1 = asyncio.Event()
        task1 = asyncio.create_task(runner1.run(stop1))
        try:
            await within(runner1.attached.wait())
            await within(idle1.wait())

            idle1.clear()
            linq.inbound(1, "one", at=clock())
            await adapter1.poll()
            await cosmetics(adapter1)
            await within(idle1.wait())
            assert peer.sends == []

            idle1.clear()
            clock.advance(seconds=3)
            linq.inbound(2, "two", at=clock())
            await adapter1.poll()
            await cosmetics(adapter1)
            await within(idle1.wait())
            assert peer.sends == []
        finally:
            stop1.set()
            await within(task1)
        await assert_runner_closed(peer, runner1)

        assert rows("SELECT state FROM main_thread_events ORDER BY seq") == [
            {"state": "queued"},
            {"state": "queued"},
        ]
        assert rows("SELECT * FROM main_thread_joins") == []
        assert linq.actions == [READ, READ]
        assert linq.texts() == []

        # Phase 2: fresh MainThread, MainThreadService, IMessageAdapter, and
        # runner at t=4 (2 s left until text 2's t=6 deadline).
        clock.advance(seconds=1)
        main2 = await MainThread.open()
        service2 = await MainThreadService.open(main2, path)
        adapter2 = IMessageAdapter(
            service2, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        service2.imessage = adapter2
        observed_delays = []

        def hold2(queued):
            delay = adapter2.dispatch_hold(queued)
            observed_delays.append(delay)
            return delay

        service2.runner._hold = hold2
        runner2 = service2.runner
        idle2 = _watch_idle(runner2)
        stop2 = asyncio.Event()
        task2 = asyncio.create_task(runner2.run(stop2))
        try:
            await within(runner2.attached.wait())
            await within(idle2.wait())
            assert peer.sends == []
            assert observed_delays[-1] == pytest.approx(2.0)

            # t=5.5: still held (0.5 s left).
            idle2.clear()
            clock.advance(seconds=1.5)
            runner2.wake.set()
            await within(idle2.wait())
            assert peer.sends == []
            assert observed_delays[-1] == pytest.approx(0.5)

            # t=6.0: third text admitted after restart extends deadline to t=9.0.
            idle2.clear()
            clock.advance(seconds=0.5)
            linq.inbound(3, "three", at=clock())
            await adapter2.poll()
            await cosmetics(adapter2)
            await within(idle2.wait())
            assert peer.sends == []
            assert observed_delays[-1] == pytest.approx(3.0)

            # t=8.5: still held.
            idle2.clear()
            clock.advance(seconds=2.5)
            runner2.wake.set()
            await within(idle2.wait())
            assert peer.sends == []

            # t=9.0: single zeta send with all three texts.
            idle2.clear()
            clock.advance(seconds=0.5)
            runner2.wake.set()
            await within(idle2.wait())

            event_rows = rows(
                "SELECT id, sent_at, delivery_id, state "
                "FROM main_thread_events ORDER BY seq"
            )
            assert len(event_rows) == 3
            head, second, third = event_rows
            assert peer.sends == [head["delivery_id"]]
            send_params = [p for m, p in peer.calls if m == "send"]
            assert len(send_params) == 1
            assert send_params[0]["text"].splitlines() == [
                f"[{head['sent_at']}] one",
                f"[{second['sent_at']}] two",
                f"[{third['sent_at']}] three",
            ]
            assert rows(
                "SELECT event_id, head_id FROM main_thread_joins ORDER BY rowid"
            ) == [
                {"event_id": second["id"], "head_id": head["id"]},
                {"event_id": third["id"], "head_id": head["id"]},
            ]
            assert [r["state"] for r in event_rows] == ["completed"] * 3
            assert rows("SELECT role, text FROM messages ORDER BY rowid")[:3] == [
                {"role": "user", "text": "one"},
                {"role": "user", "text": "two"},
                {"role": "user", "text": "three"},
            ]
            assert linq.actions == [READ, READ, READ]
            assert linq.texts() == []

            await adapter2.drain()
            assert len(linq.posts) == 1
        finally:
            stop2.set()
            await within(task2)
        await assert_runner_closed(peer, runner2)

    run_peer(tmp_path, test, MainPeer)


async def _connect_peer_client(path, *, features=()):
    """Connect a real JSON-RPC Client to MainPeer and complete hello."""
    client = await Client.connect(path)
    await client.call(
        "hello",
        protocol_version="1.2",
        features=[*FEATURES, *MAIN_FEATURES, *features],
    )
    return client


async def _fetch_peer_history(client):
    """Fetch complete durable history from MainPeer via real protocol paging."""
    joined = await client.call("session_history_and_subscribe", session_id="root")
    rows_out = await MainThreadRunner._history(client, "root", joined)
    idle = joined["status"]["state"] == "idle"
    return rows_out, idle


def test_nm283_s3_mainpeer_steer_successor_history_and_composite_replay(tmp_path):
    """NM-283 S3: real MainPeer JSON-RPC steer, lost-response reconnect,
    in-turn + unread successor history, and dormant composite replay/projection."""
    from nm_svc_agent import _main_replay
    from nm_svc_agent.zeta_client import Rejected

    async def test(peer, path):
        peer.optional = [ABORT_EXPECTED]
        peer.hold_on_send = True
        peer.texts = False
        main = await MainThread.open()
        await open_root(peer, path, main)

        head = await main.enqueue(
            inbound("h-s3", stamp=0, channel="imessage", route="chat-1")
        )
        claimed = await main.claim_next()
        await main.transition(head.id, "running")
        s1 = await main.enqueue(
            inbound("s1-in-turn", stamp=2, channel="imessage", route="chat-1")
        )
        s2 = await main.enqueue(
            inbound("s2-unread", stamp=4, channel="imessage", route="chat-1")
        )
        r1 = await main.reserve_steer(head.id)
        r2 = await main.reserve_steer(head.id)

        client = await _connect_peer_client(path, features=[ABORT_EXPECTED])
        try:
            # Start held predecessor turn via real protocol calls.
            st = await client.call("delivery_status", delivery_id=claimed.delivery_id)
            assert st == {"delivery_id": claimed.delivery_id, "status": "unknown"}
            send_res = await client.call(
                "send",
                session_id="root",
                delivery_id=claimed.delivery_id,
                text=claimed.text,
                host_context=main_thread.host_context(claimed),
            )
            assert send_res == {"accepted": True, "session_id": "root"}

            # host_context is rejected on steer.
            with pytest.raises(Rejected) as bad:
                await client.call(
                    "steer",
                    session_id="root",
                    delivery_id=r1.delivery_id,
                    text="bad",
                    host_context={"label": "nope"},
                )
            assert bad.value.code == -32602

            # Accept steer 1 cleanly; duplicate retry while queued is idempotent.
            res1 = await client.call(
                "steer",
                session_id="root",
                delivery_id=r1.delivery_id,
                text="[2026-01-01T00:00:02+00:00] s1-in-turn",
            )
            assert res1 == {"accepted": True}
            dup1 = await client.call(
                "steer",
                session_id="root",
                delivery_id=r1.delivery_id,
                text="[2026-01-01T00:00:02+00:00] s1-in-turn",
            )
            assert dup1 == {"accepted": True, "duplicate": True}
            assert peer.queued_steers == [
                (r1.delivery_id, "[2026-01-01T00:00:02+00:00] s1-in-turn")
            ]
            await main.mark_steer_queued(s1.id)

            # Lose steer 2 response AFTER peer durably accepts it -> reconnect.
            peer.fault = ("steer", "after")
            with pytest.raises(Unavailable):
                await client.call(
                    "steer",
                    session_id="root",
                    delivery_id=r2.delivery_id,
                    text="[2026-01-01T00:00:04+00:00] s2-unread",
                )
            await within(peer.fault_hit.wait())
        finally:
            await client.close()

        # Reconnect fresh Client: durable queued status survived disconnect.
        client = await _connect_peer_client(path, features=[ABORT_EXPECTED])
        try:
            st2 = await client.call("delivery_status", delivery_id=r2.delivery_id)
            assert st2 == {"delivery_id": r2.delivery_id, "status": "queued"}
            await main.mark_steer_queued(s2.id)

            # Deliver s1 in-turn inside predecessor, emit predecessor thinking+reply+end.
            peer.deliver_steer_in_turn(r1.delivery_id)
            pred_turn = f"delivery-{claimed.delivery_id}"
            peer.finish_turn(
                pred_turn,
                reason="completed",
                rows_before_end=[
                    {
                        "id": "pred-r1",
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "text": "thinking pred"},
                            {"type": "text", "text": "pred reply"},
                        ],
                    }
                ],
            )

            # Predecessor ended, but s2 is still queued -> composite holds open.
            hist, idle = await _fetch_peer_history(client)
            steers = await main.steers_for_head(head.id)
            rep_held = _main_replay.completed_turns(
                hist, None, claimed.delivery_id, idle, steers
            )
            assert rep_held.turns == ()
            assert rep_held.next_cursor is None
            assert rep_held.predecessor_ended is True
            assert rep_held.chain_open is True
            assert rep_held.delivered_steers == (r1.delivery_id,)

            # Start unread-steer successor continuation owned by r2.
            owners = peer.start_successor("succ-1")
            assert owners == (r2.delivery_id,)
            hist, idle = await _fetch_peer_history(client)
            assert idle is False
            rep_open = _main_replay.completed_turns(
                hist, None, claimed.delivery_id, idle, steers
            )
            assert rep_open.turns == ()
            assert rep_open.chain_open is True
            assert rep_open.tail_owner.continuation is True
            assert rep_open.tail_owner.owner_delivery_ids == (r2.delivery_id,)
            assert rep_open.delivered_steers == (r1.delivery_id, r2.delivery_id)

            # Finish successor -> one coalesced CompositeTurn with final terminal/cursor.
            peer.finish_turn(
                "succ-1",
                reason="completed",
                rows_before_end=[
                    {
                        "id": "succ-r1",
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "text": "thinking succ"},
                            {"type": "text", "text": "succ reply"},
                        ],
                    }
                ],
            )
            hist, idle = await _fetch_peer_history(client)
            assert idle is True
            await main.settle_steer_delivered(s1.id)
            await main.settle_steer_delivered(s2.id)
            steers = await main.steers_for_head(head.id)
            rep_done = _main_replay.completed_turns(
                hist, None, claimed.delivery_id, idle, steers
            )
            assert len(rep_done.turns) == 1
            comp = rep_done.turns[0]
            assert comp.turn.id == pred_turn
            assert comp.turn.delivery_id == claimed.delivery_id
            assert comp.turn.terminal == "completed"
            assert comp.turn.replies == (
                ("pred-r1", "pred reply"),
                ("succ-r1", "succ reply"),
            )
            assert [(s.replies_before, s.ordinal, s.text) for s in comp.turn.steps] == [
                (0, 0, "thinking pred"),
                (1, 1, "thinking succ"),
            ]
            assert comp.delivered_steers == (r1.delivery_id, r2.delivery_id)
            assert comp.successor_turn_ids == ("succ-1",)
            assert rep_done.next_cursor == "end-succ-1"

            # Project deterministically and verify restart replay is a no-op.
            await main.project("root", None, [comp.turn], rep_done.next_cursor)
            rep_after = _main_replay.completed_turns(
                hist,
                rep_done.next_cursor,
                claimed.delivery_id,
                idle,
                await main.steers_for_head(head.id),
            )
            assert rep_after.turns == ()
            assert rep_after.next_cursor == "end-succ-1"
            assert all(
                s.state == "projected" for s in await main.steers_for_head(head.id)
            )
        finally:
            await client.close()

    run_peer(tmp_path, test, MainPeer)


def test_nm283_s3_mainpeer_clear_steering_conditional_abort_and_lost_responses(
    tmp_path,
):
    """NM-283 S3: real MainPeer clear_steering (no-param, 0 vs >0 counts),
    owner-correct conditional foreground abort on predecessor vs continuation,
    lost clear/abort responses across reconnect, and production runner invariance."""
    from nm_svc_agent import _main_replay
    from nm_svc_agent.zeta_client import Rejected

    async def test(peer, path):
        peer.optional = [ABORT_EXPECTED]
        peer.hold_on_send = True
        peer.texts = False
        main = await MainThread.open()
        await open_root(peer, path, main)

        # Case 1: predecessor running with queued steer -> clear_steering (lost
        # response) + conditional abort naming predecessor (wrong owner skipped).
        head1 = await main.enqueue(
            inbound("h-stop-1", stamp=0, channel="imessage", route="chat-1")
        )
        claimed1 = await main.claim_next()
        await main.transition(head1.id, "running")
        s1 = await main.enqueue(
            inbound("s-clear-1", stamp=1, channel="imessage", route="chat-1")
        )
        r1 = await main.reserve_steer(head1.id)

        client = await _connect_peer_client(path, features=[ABORT_EXPECTED])
        try:
            await client.call("delivery_status", delivery_id=claimed1.delivery_id)
            await client.call(
                "send",
                session_id="root",
                delivery_id=claimed1.delivery_id,
                text=claimed1.text,
                host_context=main_thread.host_context(claimed1),
            )
            await client.call(
                "steer",
                session_id="root",
                delivery_id=r1.delivery_id,
                text="s-clear-1",
            )
            await main.mark_steer_queued(s1.id)
            await main.request_stop(s1.id, channel="imessage", external_thread="chat-1")

            # clear_steering rejects any non-empty params.
            with pytest.raises(Rejected) as bad_clear:
                await client.call("clear_steering", session_id="root")
            assert bad_clear.value.code == -32602

            # Pure stop plan: need_clear_steering=True, predecessor owner proven.
            hist, idle = await _fetch_peer_history(client)
            sp = await main.stop_plan(head1.id)
            rep = _main_replay.completed_turns(
                hist, None, sp.head_delivery_id, idle, sp.steers
            )
            dec = _main_replay.plan_stop(
                head_delivery_id=sp.head_delivery_id,
                steers=sp.steers,
                replay=rep,
                idle=idle,
                awaiting_fallback_ids=set(sp.awaiting_fallback_ids),
            )
            assert dec.need_clear_steering is True
            assert dec.running_owner == "predecessor"
            assert dec.abort_delivery_id == claimed1.delivery_id

            # Lose clear_steering response AFTER durable effect.
            peer.fault = ("clear_steering", "after")
            with pytest.raises(Unavailable):
                await client.call("clear_steering")
            await within(peer.fault_hit.wait())
        finally:
            await client.close()

        # Reconnect: per-ID delivery_status + durable history reveal dropped
        # (not guessed from count), and retrying the dropped ID stays rejected.
        client = await _connect_peer_client(path, features=[ABORT_EXPECTED])
        try:
            assert await client.call("delivery_status", delivery_id=r1.delivery_id) == {
                "delivery_id": r1.delivery_id,
                "status": "dropped",
            }
            hist_after_clear, _ = await _fetch_peer_history(client)
            clear_rows = [
                row
                for row in hist_after_clear
                if row.get("event") == "delivery_status"
                and row.get("delivery_id") == r1.delivery_id
            ]
            assert clear_rows == [
                {
                    "id": f"steer-drop-{r1.delivery_id}",
                    "role": "system",
                    "event": "delivery_status",
                    "delivery_id": r1.delivery_id,
                    "method": "steer",
                    "status": "dropped",
                    "reason": "clear",
                    "content": [{"type": "text", "text": "s-clear-1"}],
                }
            ]
            # Retrying clear_steering now returns cleared=0 and emits no extra row.
            assert await client.call("clear_steering") == {"cleared": 0}
            # Retrying the dropped steer ID returns exact dropped duplicate with no effect.
            assert await client.call(
                "steer",
                session_id="root",
                delivery_id=r1.delivery_id,
                text="s-clear-1",
            ) == {"accepted": False, "duplicate": True, "status": "dropped"}
            assert peer.queued_steers == []
            assert (
                sum(
                    1
                    for row in peer.history
                    if row.get("event") == "delivery_status"
                    and row.get("delivery_id") == r1.delivery_id
                )
                == 1
            )
            await main.cancel_stopped_steer(s1.id, status="dropped")

            # Wrong expected_delivery_id (steer ID) on predecessor is skipped.
            skipped = await client.call(
                "abort", scope="foreground", expected_delivery_id=r1.delivery_id
            )
            assert skipped == {"aborted": False, "skipped": "other_turn"}
            assert peer.running_turn is True

            # Lose conditional abort response AFTER durable predecessor abort.
            peer.fault = ("abort", "after")
            with pytest.raises(Unavailable):
                await client.call(
                    "abort",
                    scope="foreground",
                    expected_delivery_id=claimed1.delivery_id,
                )
            await within(peer.fault_hit.wait())
        finally:
            await client.close()

        # Reconnect: predecessor is now terminal user_stop, session idle.
        client = await _connect_peer_client(path, features=[ABORT_EXPECTED])
        try:
            hist, idle = await _fetch_peer_history(client)
            assert idle is True
            sp = await main.stop_plan(head1.id)
            rep = _main_replay.completed_turns(
                hist, None, sp.head_delivery_id, idle, sp.steers
            )
            dec = _main_replay.plan_stop(
                head_delivery_id=sp.head_delivery_id,
                steers=sp.steers,
                replay=rep,
                idle=idle,
            )
            assert dec.ready_to_finalize is True
            assert len(rep.turns) == 1 and rep.turns[0].turn.terminal == "user_stop"
            await main.project("root", None, [rep.turns[0].turn], rep.next_cursor)
            cursor1 = rep.next_cursor

            # Case 2: steer-owned continuation running after clear raced with delivery.
            head2 = await main.enqueue(
                inbound("h-stop-2", stamp=10, channel="imessage", route="chat-1")
            )
            claimed2 = await main.claim_next()
            await main.transition(head2.id, "running")
            s2 = await main.enqueue(
                inbound("s-cont-2", stamp=11, channel="imessage", route="chat-1")
            )
            r2 = await main.reserve_steer(head2.id)

            await client.call("delivery_status", delivery_id=claimed2.delivery_id)
            await client.call(
                "send",
                session_id="root",
                delivery_id=claimed2.delivery_id,
                text=claimed2.text,
                host_context=main_thread.host_context(claimed2),
            )
            await client.call(
                "steer",
                session_id="root",
                delivery_id=r2.delivery_id,
                text="s-cont-2",
            )
            await main.mark_steer_queued(s2.id)
            peer.finish_turn(f"delivery-{claimed2.delivery_id}", reason="completed")
            # Delivery race: successor starts before clear_steering runs.
            peer.start_successor("succ-stop-2")
            assert await client.call("clear_steering") == {"cleared": 0}
            assert await client.call("delivery_status", delivery_id=r2.delivery_id) == {
                "delivery_id": r2.delivery_id,
                "status": "delivered",
            }
            await main.request_stop(head2.id, channel="web")

            hist, idle = await _fetch_peer_history(client)
            sp2 = await main.stop_plan(head2.id)
            rep2 = _main_replay.completed_turns(
                hist, cursor1, sp2.head_delivery_id, idle, sp2.steers
            )
            dec2 = _main_replay.plan_stop(
                head_delivery_id=sp2.head_delivery_id,
                steers=sp2.steers,
                replay=rep2,
                idle=idle,
            )
            assert dec2.running_owner == "continuation"
            assert dec2.owner_delivery_ids == (r2.delivery_id,)
            assert dec2.abort_delivery_id == r2.delivery_id
            assert dec2.settle_delivered_ids == (s2.id,)

            # Original head ID is rejected by MainPeer as other_turn.
            assert await client.call(
                "abort",
                scope="foreground",
                expected_delivery_id=claimed2.delivery_id,
            ) == {"aborted": False, "skipped": "other_turn"}
            assert peer.running_turn is True

            # Mapped steer delivery ID aborts the continuation cleanly.
            assert await client.call(
                "abort",
                scope="foreground",
                expected_delivery_id=dec2.abort_delivery_id,
            ) == {"aborted": True}
            assert peer.running_turn is False

            # Project the stopped composite turn so replay cursor advances past it.
            await main.settle_steer_delivered(s2.id)
            hist_done2, idle_done2 = await _fetch_peer_history(client)
            assert idle_done2 is True
            rep_done2 = _main_replay.completed_turns(
                hist_done2,
                cursor1,
                sp2.head_delivery_id,
                idle_done2,
                await main.steers_for_head(head2.id),
            )
            assert len(rep_done2.turns) == 1
            assert rep_done2.turns[0].turn.terminal == "user_stop"
            await main.project(
                "root", cursor1, [rep_done2.turns[0].turn], rep_done2.next_cursor
            )

            # Also verify evicted status and -32010 retry error on MainPeer.
            peer.evicted_outcomes["evicted-id"] = "dropped"
            assert await client.call("delivery_status", delivery_id="evicted-id") == {
                "delivery_id": "evicted-id",
                "status": "evicted",
                "outcome": "dropped",
            }
            with pytest.raises(Rejected) as evicted_err:
                await client.call(
                    "steer",
                    session_id="root",
                    delivery_id="evicted-id",
                    text="retry evicted",
                )
            assert evicted_err.value.code == -32010
            assert evicted_err.value.data == {"outcome": "dropped"}
            assert peer.queued_steers == []
        finally:
            await client.close()

        # Production MainThreadRunner still never calls steer or clear_steering.
        peer.hold_on_send = False
        peer.texts = True
        peer.calls.clear()
        normal = await main.enqueue(
            inbound("plain-prod", stamp=30, channel="imessage", route="chat-1")
        )
        runner = runner_for(main, path)
        await runner.run(until_idle())
        await assert_runner_closed(peer, runner)
        called_methods = [m for m, _ in peer.calls]
        assert "steer" not in called_methods
        assert "clear_steering" not in called_methods
        assert peer.sends[-1] == normal.delivery_id

    run_peer(tmp_path, test, MainPeer)


def test_nm283_s3_mainpeer_clear_dropped_and_evicted_delivery_id_semantics(tmp_path):
    """NM-283 S3: real JSON-RPC Client coverage of pinned zeta clear_steering
    history rows, dropped duplicate retries, lost clear_steering reconnect, and
    evicted delivery_id -32010 responses without side effects."""
    from nm_svc_agent import _main_replay
    from nm_svc_agent.zeta_client import Rejected

    async def test(peer, path):
        peer.optional = [ABORT_EXPECTED]
        peer.hold_on_send = True
        peer.texts = False
        main = await MainThread.open()
        await open_root(peer, path, main)

        head = await main.enqueue(
            inbound("h-clear", stamp=0, channel="imessage", route="chat-1")
        )
        claimed = await main.claim_next()
        await main.transition(head.id, "running")

        client = await _connect_peer_client(path, features=[ABORT_EXPECTED])
        try:
            await client.call("delivery_status", delivery_id=claimed.delivery_id)
            await client.call(
                "send",
                session_id="root",
                delivery_id=claimed.delivery_id,
                text=claimed.text,
                host_context=main_thread.host_context(claimed),
            )

            # Accept two steers and verify queued duplicate replay has no second effect.
            assert await client.call(
                "steer",
                session_id="root",
                delivery_id="st-clear-1",
                text="first queued steer",
            ) == {"accepted": True}
            assert await client.call(
                "steer",
                session_id="root",
                delivery_id="st-clear-1",
                text="first queued steer",
            ) == {"accepted": True, "duplicate": True}
            assert await client.call(
                "steer",
                session_id="root",
                delivery_id="st-clear-2",
                text="second queued steer",
            ) == {"accepted": True}
            assert peer.queued_steers == [
                ("st-clear-1", "first queued steer"),
                ("st-clear-2", "second queued steer"),
            ]

            # clear_steering drops both, returns cleared=2, and emits terminal history rows.
            assert await client.call("clear_steering") == {"cleared": 2}
            assert peer.queued_steers == []
            for did in ("st-clear-1", "st-clear-2"):
                assert await client.call("delivery_status", delivery_id=did) == {
                    "delivery_id": did,
                    "status": "dropped",
                }
            hist, idle = await _fetch_peer_history(client)
            assert idle is False
            drop_rows = [
                row
                for row in hist
                if row.get("event") == "delivery_status"
                and row.get("delivery_id") in ("st-clear-1", "st-clear-2")
            ]
            assert drop_rows == [
                {
                    "id": "steer-drop-st-clear-1",
                    "role": "system",
                    "event": "delivery_status",
                    "delivery_id": "st-clear-1",
                    "method": "steer",
                    "status": "dropped",
                    "reason": "clear",
                    "content": [{"type": "text", "text": "first queued steer"}],
                },
                {
                    "id": "steer-drop-st-clear-2",
                    "role": "system",
                    "event": "delivery_status",
                    "delivery_id": "st-clear-2",
                    "method": "steer",
                    "status": "dropped",
                    "reason": "clear",
                    "content": [{"type": "text", "text": "second queued steer"}],
                },
            ]
            # Composite replay validates dropped rows and never marks them delivered.
            rep = _main_replay.completed_turns(
                hist, None, claimed.delivery_id, idle, ()
            )
            assert rep.delivered_steers == ()

            # Second clear_steering is a no-op and emits no duplicate history rows.
            history_len = len(peer.history)
            assert await client.call("clear_steering") == {"cleared": 0}
            assert len(peer.history) == history_len

            # Retrying a cleared/dropped steer ID returns exact dropped duplicate, no effect.
            assert await client.call(
                "steer",
                session_id="root",
                delivery_id="st-clear-1",
                text="first queued steer",
            ) == {"accepted": False, "duplicate": True, "status": "dropped"}
            assert peer.queued_steers == []
            assert len(peer.history) == history_len
            assert await client.call("delivery_status", delivery_id="st-clear-1") == {
                "delivery_id": "st-clear-1",
                "status": "dropped",
            }

            # Lost clear_steering response after durable effect -> reconnect and reconcile.
            assert await client.call(
                "steer",
                session_id="root",
                delivery_id="st-clear-lost",
                text="lost clear steer",
            ) == {"accepted": True}
            peer.fault = ("clear_steering", "after")
            with pytest.raises(Unavailable):
                await client.call("clear_steering")
            await within(peer.fault_hit.wait())
        finally:
            await client.close()

        client = await _connect_peer_client(path, features=[ABORT_EXPECTED])
        try:
            assert await client.call(
                "delivery_status", delivery_id="st-clear-lost"
            ) == {
                "delivery_id": "st-clear-lost",
                "status": "dropped",
            }
            hist_reconnected, _ = await _fetch_peer_history(client)
            lost_rows = [
                row
                for row in hist_reconnected
                if row.get("event") == "delivery_status"
                and row.get("delivery_id") == "st-clear-lost"
            ]
            assert lost_rows == [
                {
                    "id": "steer-drop-st-clear-lost",
                    "role": "system",
                    "event": "delivery_status",
                    "delivery_id": "st-clear-lost",
                    "method": "steer",
                    "status": "dropped",
                    "reason": "clear",
                    "content": [{"type": "text", "text": "lost clear steer"}],
                }
            ]
            assert await client.call("clear_steering") == {"cleared": 0}
            assert await client.call(
                "steer",
                session_id="root",
                delivery_id="st-clear-lost",
                text="lost clear steer",
            ) == {"accepted": False, "duplicate": True, "status": "dropped"}
            assert peer.queued_steers == []

            # Evicted IDs (via drop_steer(evicted=True) and all retained outcomes)
            # return JSON-RPC -32010 with data.outcome and cause no second effect.
            assert await client.call(
                "steer",
                session_id="root",
                delivery_id="st-evict-drop",
                text="evicted dropped steer",
            ) == {"accepted": True}
            peer.drop_steer("st-evict-drop", reason="turn_end", evicted=True)
            peer.evicted_outcomes["st-evict-delivered"] = "delivered"
            peer.evicted_outcomes["st-evict-queued"] = "queued"

            history_len_before_evicted = len(peer.history)
            for ev_id, expected_outcome in (
                ("st-evict-drop", "dropped"),
                ("st-evict-delivered", "delivered"),
                ("st-evict-queued", "queued"),
            ):
                assert await client.call("delivery_status", delivery_id=ev_id) == {
                    "delivery_id": ev_id,
                    "status": "evicted",
                    "outcome": expected_outcome,
                }
                with pytest.raises(Rejected) as err:
                    await client.call(
                        "steer",
                        session_id="root",
                        delivery_id=ev_id,
                        text="retry evicted",
                    )
                assert err.value.code == -32010
                assert err.value.data == {"outcome": expected_outcome}
                assert peer.queued_steers == []
                assert len(peer.history) == history_len_before_evicted

            # Lookup precedes running-turn check: both dropped and evicted retries
            # remain deterministic after the turn finishes (session idle).
            peer.finish_turn(f"delivery-{claimed.delivery_id}", reason="completed")
            assert peer.running_turn is False
            history_len_idle = len(peer.history)
            sends_before = list(peer.sends)
            envelopes_before = len(peer.envelopes)

            assert await client.call(
                "steer",
                session_id="root",
                delivery_id="st-clear-1",
                text="retry dropped while idle",
            ) == {"accepted": False, "duplicate": True, "status": "dropped"}
            with pytest.raises(Rejected) as idle_evicted:
                await client.call(
                    "steer",
                    session_id="root",
                    delivery_id="st-evict-drop",
                    text="retry evicted while idle",
                )
            assert idle_evicted.value.code == -32010
            assert idle_evicted.value.data == {"outcome": "dropped"}

            # Retrying an evicted ID via send also returns -32010 with no effect.
            with pytest.raises(Rejected) as send_evicted:
                await client.call(
                    "send",
                    session_id="root",
                    delivery_id="st-evict-delivered",
                    text="retry evicted on send",
                    host_context=main_thread.host_context(claimed),
                )
            assert send_evicted.value.code == -32010
            assert send_evicted.value.data == {"outcome": "delivered"}
            assert peer.queued_steers == []
            assert len(peer.history) == history_len_idle
            assert peer.sends == sends_before
            assert len(peer.envelopes) == envelopes_before
        finally:
            await client.close()

    run_peer(tmp_path, test, MainPeer)


# NM-283 Slice 4: End-to-end real MainPeer + fake Linq activation journeys.


class _StubTools:
    """Minimal MCP binding surface so tests invoke real runner._mutate(message())."""

    def begin_main(self, conversation_id, mutate):
        return {"url": "http://127.0.0.1:0/mcp", "token": "t"}

    def end_main(self):
        pass

    def valid(self, headers):
        return True


def _s4_message_call_rows(call_id, text, receipt, *, turn_text=None, thinking=None):
    """Real zeta history rows for a message() tool call and its MCP receipt."""
    parts = []
    if thinking:
        parts.append({"type": "thinking", "text": thinking})
    if turn_text:
        parts.append({"type": "text", "text": turn_text})
    parts.append(
        {
            "type": "tool_use",
            "tool_call": {
                "id": call_id,
                "name": "nm__message",
                "arguments": {"text": text},
                "arguments_truncated": False,
            },
        }
    )
    return [
        {"id": f"asst-{call_id}", "role": "assistant", "content": parts},
        {
            "id": f"res-{call_id}",
            "role": "tool",
            "tool_result": {
                "tool_call_id": call_id,
                "content": json.dumps({"ok": True, "receipt": receipt}),
                "is_error": False,
            },
        },
    ]


async def _s4_call_message(runner, text, *, reply_to=None, attachments=()):
    from nm_svc_agent import message_tool

    arguments = {"text": text}
    if reply_to is not None:
        arguments["reply_to"] = reply_to
    if attachments:
        arguments["attachments"] = list(attachments)
    validated = message_tool.prepare(arguments)
    return await runner._mutate(validated, ["h"])


async def _s4_wait_condition(predicate, timeout=5.0):
    async def loop():
        while not predicate():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(loop(), timeout)


def _watch_continuation(runner):
    """Set when the runner enters `_wait_for_continuation` (replay settled)."""
    waiting = asyncio.Event()
    original = runner._wait_for_continuation

    async def wait(*args, **kwargs):
        waiting.set()
        return await original(*args, **kwargs)

    runner._wait_for_continuation = wait
    return waiting


def _s4_setup_artifacts(monkeypatch, store):
    from nm_svc_agent import media as media_mod

    def artifact(aid):
        if aid not in store:
            raise media_mod.Refused("not_found")
        meta, _ = store[aid]
        return meta

    monkeypatch.setattr(media_mod, "artifact", artifact)
    monkeypatch.setattr(
        media_mod, "content", lambda aid: store[aid][1] if aid in store else None
    )


async def _s4_make_stack(peer, path, *, clock=None, linq=None, with_tools=True):
    from nm_svc_agent.imessage import IMessageAdapter
    from nm_svc_agent.main_service import MainThreadService
    from test_native_agent_imessage import ENV, Clock, MultipartFakeLinq

    clock = clock or Clock()
    linq = linq or MultipartFakeLinq(clock)
    main = await MainThread.open()
    service = await MainThreadService.open(
        main, path, tools=_StubTools() if with_tools else None
    )
    adapter = IMessageAdapter(
        service, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
    )
    service.imessage = adapter
    service.runner._hold = adapter.dispatch_hold
    return main, service, adapter, linq, clock, service.runner


def test_imessage_running_turn_text_is_steered_into_one_composite_reply(
    tmp_path, monkeypatch
):
    """NM-283 S4 Journey 3: same-chat text admitted during a running iMessage
    turn is steered via real JSON-RPC steer (no host_context), settles to
    joined/delivered/projected, coalesces multiple held message() calls with
    media into one multipart Linq POST, keeps immediate acknowledgements
    separate, and never steers non-matching boundaries."""
    from nm_svc_agent import imessage, tapback
    from nm_svc_agent.main_thread import release_id_for_head
    from test_native_agent_imessage import (
        CHAT,
        OTHER_CHAT,
        READ,
        _legacy_pre_nm283_outbox_next,
        chat,
        cosmetics,
    )

    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")
    artifacts = {
        "art-1": (
            {"id": "art-1", "name": "a.png", "mime": "image/png", "size": 5},
            b"img-1",
        ),
        "art-2": (
            {"id": "art-2", "name": "b.pdf", "mime": "application/pdf", "size": 5},
            b"pdf-2",
        ),
    }
    _s4_setup_artifacts(monkeypatch, artifacts)

    async def test(peer, path):
        peer.optional = [ABORT_EXPECTED]
        peer.hold_on_send = True
        peer.texts = False
        boot = await MainThread.open()
        await open_root(peer, path, boot)

        main, service, adapter, linq, clock, runner = await _s4_make_stack(peer, path)
        linq.chats.append(chat(id=OTHER_CHAT))
        linq.messages[OTHER_CHAT] = []
        await adapter.poll()
        clock.advance(minutes=1)

        idle = _watch_idle(runner)
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        try:
            await within(runner.attached.wait())
            await within(idle.wait())

            # Admit head text and advance past 3s debounce so it claims & runs.
            idle.clear()
            peer.send_hit.clear()
            head_ext = linq.inbound(1, "head text", at=clock())
            await adapter.poll()
            await cosmetics(adapter)
            clock.advance(seconds=3)
            runner.wake.set()
            await within(peer.send_hit.wait())
            await _s4_wait_condition(
                lambda: (
                    rows("SELECT state FROM main_thread_events ORDER BY seq")[0][
                        "state"
                    ]
                    == "running"
                )
            )
            head_row = rows("SELECT * FROM main_thread_events ORDER BY seq")[0]
            head_id = head_row["id"]

            # Agent makes first held message() call with reply_to + media 1.
            r1 = await _s4_call_message(
                runner,
                "first part",
                reply_to=head_id,
                attachments=[{"artifact_id": "art-1"}],
            )
            assert r1 == {"id": r1["id"], "attachments": 1}
            assert rows("SELECT message_id,head_id FROM main_thread_message_holds") == [
                {"message_id": r1["id"], "head_id": head_id}
            ]
            assert await main.next_outbound("imessage") is None
            assert rows("SELECT * FROM main_thread_reply_releases") == []

            # While head runs, admit same-chat follow-up, then boundary events
            # (web, other chat, tapback) that must never steer.
            peer.steer_hit.clear()
            clock.advance(seconds=1)
            linq.inbound(2, "in-turn follow-up", at=clock())
            await adapter.poll()
            await cosmetics(adapter)
            await within(peer.steer_hit.wait())
            await _s4_wait_condition(
                lambda: (
                    rows("SELECT state FROM main_thread_steers")
                    == [{"state": "queued"}]
                )
            )

            assert linq.actions == [READ, READ]
            assert linq.multipart_posts == []

            # Enqueue boundary events behind running head: web, other chat, tapback.
            web_ev = await service.enqueue(inbound("web-later", stamp=10))
            clock.advance(seconds=1)
            linq.inbound(3, "other chat", at=clock(), chat_id=OTHER_CHAT)
            await adapter.poll()
            tap_ev = await service.enqueue(
                inbound(
                    f"{tapback.EVENT_PREFIX}tap1",
                    stamp=12,
                    channel="imessage",
                    route=CHAT,
                )
            )
            runner.wake.set()
            await asyncio.sleep(0.05)

            # Only the single same-chat follow-up was steered; exact RPC shape (no host_context).
            steer_calls = [p for m, p in peer.calls if m == "steer"]
            assert len(steer_calls) == 1
            steer_row = rows("SELECT * FROM main_thread_steers")[0]
            follow_row = rows(
                "SELECT * FROM main_thread_events WHERE id=?", (steer_row["event_id"],)
            )[0]
            assert steer_calls[0] == {
                "session_id": "root",
                "delivery_id": steer_row["delivery_id"],
                "text": f"[{follow_row['sent_at']}] in-turn follow-up",
            }
            assert "host_context" not in steer_calls[0]
            assert steer_row["delivery_id"] != follow_row["delivery_id"]
            assert follow_row["state"] == "steering"

            # Deliver steer in-turn, agent makes second held message() call + media 2.
            peer.deliver_steer_in_turn(steer_row["delivery_id"])
            r2 = await _s4_call_message(
                runner,
                "second part",
                attachments=[{"artifact_id": "art-2"}],
            )
            assert r2 == {"id": r2["id"], "attachments": 1}

            # Finish predecessor turn and emit live agent_end.
            pred_turn = f"delivery-{head_row['delivery_id']}"
            peer.finish_turn(
                pred_turn,
                reason="completed",
                rows_before_end=[
                    *_s4_message_call_rows(
                        "call-m1",
                        "first part",
                        r1,
                        turn_text="pred web reply",
                        thinking="pred thought",
                    ),
                    *_s4_message_call_rows(
                        "call-m2",
                        "second part",
                        r2,
                        turn_text="after steer reply",
                        thinking="after steer thought",
                    ),
                ],
            )
            # Let non-steered queued items finish cleanly after head settles.
            peer.hold_on_send = False
            await peer.live_terminal("agent_end")
            await _s4_wait_condition(
                lambda: (
                    rows("SELECT state FROM main_thread_events WHERE id=?", (head_id,))[
                        0
                    ]["state"]
                    == "completed"
                )
            )

            # Assert durable state for head + steered follow-up.
            assert rows("SELECT event_id,head_id FROM main_thread_joins") == [
                {"event_id": follow_row["id"], "head_id": head_id}
            ]
            st_done = rows("SELECT * FROM main_thread_steers")[0]
            assert (st_done["state"], st_done["outcome"]) == ("projected", "delivered")
            assert st_done["settled_at"] and st_done["projected_at"]
            for eid in (head_id, follow_row["id"]):
                assert rows(
                    "SELECT state FROM main_thread_events WHERE id=?", (eid,)
                ) == [{"state": "completed"}]
                assert rows(
                    "SELECT reason FROM main_thread_terminals WHERE event_id=?", (eid,)
                ) == [{"reason": "completed"}]
            # Each source event has exactly one receipt.
            assert (
                len(
                    rows(
                        "SELECT id FROM main_thread_receipts WHERE event_id IN (?,?)",
                        (head_id, follow_row["id"]),
                    )
                )
                == 2
            )
            # Transcript preserves both user inputs and both individual message() calls.
            user_msgs = rows(
                "SELECT text,delivery_id FROM messages WHERE role='user' ORDER BY rowid"
            )[:2]
            assert user_msgs == [
                {"text": "head text", "delivery_id": head_row["delivery_id"]},
                {"text": "in-turn follow-up", "delivery_id": follow_row["delivery_id"]},
            ]
            sent_rows = rows(
                "SELECT text,state FROM messages WHERE role='assistant' AND state='sent' ORDER BY rowid"
            )
            assert sent_rows == [
                {"text": "first part", "state": "sent"},
                {"text": "attached a.png", "state": "sent"},
                {"text": "second part", "state": "sent"},
                {"text": "attached b.pdf", "state": "sent"},
            ]
            # Exactly one deterministic release row exists before drain.
            rel_id = release_id_for_head(head_id)
            rel_rows = rows("SELECT * FROM main_thread_reply_releases")
            assert len(rel_rows) == 1
            assert rel_rows[0]["id"] == rel_id
            assert rel_rows[0]["reply_to"] == head_ext
            assert rel_rows[0]["outcome"] is None

            # Boundary events ran separately, never joined or steered.
            assert web_ev.id not in {
                r["event_id"] for r in rows("SELECT event_id FROM main_thread_steers")
            }
            assert tap_ev.id not in {
                r["event_id"] for r in rows("SELECT event_id FROM main_thread_steers")
            }
        finally:
            stop.set()
            if not task.done():
                try:
                    await asyncio.wait_for(task, 5)
                except TimeoutError:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)

        # Drain outbox: exactly ONE multipart Linq POST for the composite reply.
        clock.advance(seconds=5)
        await adapter.drain()
        rel_key = imessage.release_idempotency_key(rel_id)
        release_posts = [p for p in linq.multipart_posts if p[0] == rel_key]
        assert len(release_posts) == 1
        att1_id, att2_id = linq.create_calls[0][0], linq.create_calls[1][0]
        assert release_posts[0] == (
            rel_key,
            CHAT,
            [
                {"type": "text", "value": "first part\n\nsecond part"},
                {"type": "media", "attachment_id": att1_id},
                {"type": "media", "attachment_id": att2_id},
            ],
            head_ext,
        )
        # Atomic ack of release + all held source messages/media; legacy outbox empty.
        rel_done = rows(
            "SELECT outcome,acknowledged_at FROM main_thread_reply_releases WHERE id=?",
            (rel_id,),
        )[0]
        assert rel_done["outcome"] == "sent" and rel_done["acknowledged_at"]
        for row in rows("SELECT acknowledged_at FROM main_thread_messages"):
            assert row["acknowledged_at"] == rel_done["acknowledged_at"]
        for row in rows("SELECT acknowledged_at FROM main_thread_message_media"):
            assert row["acknowledged_at"] == rel_done["acknowledged_at"]
        assert rows("SELECT * FROM imessage_release_media") == []
        assert {
            r["attachment_id"]
            for r in rows("SELECT attachment_id FROM imessage_attachment_trash")
        } == {att1_id, att2_id}
        assert await main.next_outbound("imessage") is None
        assert _legacy_pre_nm283_outbox_next() is None

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("case", ["refused_unknown", "dropped", "evicted_dropped"])
def test_imessage_steer_refused_falls_back_to_next_claim_never_alone(
    tmp_path, monkeypatch, case
):
    """NM-283 S4 Journey 6: refusal+unknown, accepted+dropped, and
    evicted(outcome=dropped) without stop retain the dropped steer mapping,
    return the source to queued without letting newer texts jump ahead, and
    join source + follow-up in the next ordinary claim using source's original
    delivery_id."""
    from test_native_agent_imessage import cosmetics

    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")

    async def test(peer, path):
        peer.optional = [ABORT_EXPECTED]
        peer.hold_on_send = True
        peer.texts = False
        boot = await MainThread.open()
        await open_root(peer, path, boot)

        _main, _service, adapter, linq, clock, runner = await _s4_make_stack(peer, path)
        await adapter.poll()
        clock.advance(minutes=1)

        idle = _watch_idle(runner)
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        try:
            await within(runner.attached.wait())
            await within(idle.wait())

            # Start head turn.
            idle.clear()
            peer.send_hit.clear()
            linq.inbound(1, "head", at=clock())
            await adapter.poll()
            await cosmetics(adapter)
            clock.advance(seconds=3)
            runner.wake.set()
            await within(peer.send_hit.wait())
            await _s4_wait_condition(
                lambda: (
                    rows("SELECT state FROM main_thread_events ORDER BY seq")[0][
                        "state"
                    ]
                    == "running"
                )
            )
            head_row = rows("SELECT * FROM main_thread_events ORDER BY seq")[0]

            if case == "refused_unknown":
                peer.steer_refuse = (-32005, "no turn is running")

            peer.steer_hit.clear()
            clock.advance(seconds=1)
            linq.inbound(2, "fallback-first", at=clock())
            await adapter.poll()
            await within(peer.steer_hit.wait())

            if case == "refused_unknown":
                await _s4_wait_condition(
                    lambda: (
                        rows("SELECT state FROM main_thread_steers")
                        == [{"state": "dropped"}]
                    )
                )
            else:
                await _s4_wait_condition(
                    lambda: (
                        rows("SELECT state FROM main_thread_steers")
                        == [{"state": "queued"}]
                    )
                )

            steer_row = rows("SELECT * FROM main_thread_steers")[0]

            if case in ("dropped", "evicted_dropped"):
                peer.drop_steer(
                    steer_row["delivery_id"],
                    reason="turn_end",
                    evicted=(case == "evicted_dropped"),
                )

            # Admit a second same-chat follow-up BEFORE head ends.
            clock.advance(seconds=1)
            linq.inbound(3, "fallback-second", at=clock())
            await adapter.poll()
            runner.wake.set()
            # Second text must NOT jump ahead of the refused/dropped source.
            await _s4_wait_condition(
                lambda: (
                    rows("SELECT state FROM main_thread_steers")
                    == [{"state": "dropped"}]
                )
            )
            await asyncio.sleep(0.05)
            assert len(rows("SELECT * FROM main_thread_steers")) == 1

            # Finish head turn -> dropped steer reconciles back to queued,
            # then ordinary claim joins fallback-first + fallback-second!
            pred_turn = f"delivery-{head_row['delivery_id']}"
            peer.finish_turn(
                pred_turn,
                reason="completed",
                rows_before_end=[main_reply(pred_turn, "head done")],
            )
            peer.hold_on_send = False
            peer.send_hit.clear()
            await peer.live_terminal("agent_end")

            # Wait until head completes, then advance clock past fallback burst debounce.
            await _s4_wait_condition(
                lambda: (
                    rows(
                        "SELECT state FROM main_thread_events WHERE id=?",
                        (head_row["id"],),
                    )[0]["state"]
                    == "completed"
                )
            )
            clock.advance(seconds=5)
            runner.wake.set()
            await within(peer.send_hit.wait())
            await _s4_wait_condition(
                lambda: all(
                    r["state"] == "completed"
                    for r in rows(
                        "SELECT state FROM main_thread_events WHERE channel='imessage'"
                    )
                )
            )

            # Verify fallback used original delivery_id and joined both texts in ONE send.
            imsg_events = rows(
                "SELECT id,delivery_id,sent_at,state FROM main_thread_events "
                "WHERE channel='imessage' ORDER BY seq"
            )
            assert len(imsg_events) == 3
            h_ev, fb1_ev, fb2_ev = imsg_events
            assert peer.sends[:2] == [h_ev["delivery_id"], fb1_ev["delivery_id"]]
            assert steer_row["delivery_id"] not in peer.sends
            fb_send = [p for m, p in peer.calls if m == "send"][1]
            assert fb_send["delivery_id"] == fb1_ev["delivery_id"]
            assert fb_send["text"].splitlines() == [
                f"[{fb1_ev['sent_at']}] fallback-first",
                f"[{fb2_ev['sent_at']}] fallback-second",
            ]
            # Dropped steer mapping retained permanently; fb2 joined to fb1 (never head).
            final_steer = rows(
                "SELECT state,outcome,settled_at,projected_at FROM main_thread_steers WHERE event_id=?",
                (fb1_ev["id"],),
            )[0]
            assert (final_steer["state"], final_steer["outcome"]) == (
                "dropped",
                "dropped",
            )
            assert final_steer["settled_at"] is not None
            assert final_steer["projected_at"] is None
            assert rows(
                "SELECT event_id,head_id FROM main_thread_joins ORDER BY rowid"
            ) == [{"event_id": fb2_ev["id"], "head_id": fb1_ev["id"]}]
        finally:
            stop.set()
            if not task.done():
                try:
                    await asyncio.wait_for(task, 5)
                except TimeoutError:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)

    run_peer(tmp_path, test, MainPeer)


def test_imessage_steer_accepted_lost_response_reconciles_exactly_once_after_restart(
    tmp_path, monkeypatch
):
    """NM-283 S4 Journeys 7 & 8:
    (A) Lost steer RPC response after peer durably accepted keeps mapping
    reserved across disconnect; restarted runner reconciles delivery_status=queued
    without resending steer or falling back.
    (B) Restart after delivered settlement and before projection (plus stale
    cursor replay) projects transcript, release, and physical Linq reply once."""
    from nm_svc_agent import imessage
    from nm_svc_agent.main_thread import release_id_for_head
    from test_native_agent_imessage import CHAT, _legacy_pre_nm283_outbox_next

    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")

    async def test(peer, path):
        peer.optional = [ABORT_EXPECTED]
        peer.hold_on_send = True
        peer.texts = False
        boot = await MainThread.open()
        await open_root(peer, path, boot)

        _main1, _service1, adapter1, linq, clock, runner1 = await _s4_make_stack(
            peer, path
        )
        await adapter1.poll()
        clock.advance(minutes=1)

        # Phase 1: start head, lose steer response AFTER peer commits acceptance.
        idle1 = _watch_idle(runner1)
        stop1 = asyncio.Event()
        task1 = asyncio.create_task(runner1.run(stop1))
        try:
            await within(runner1.attached.wait())
            await within(idle1.wait())

            peer.send_hit.clear()
            linq.inbound(1, "head-lost", at=clock())
            await adapter1.poll()
            clock.advance(seconds=3)
            runner1.wake.set()
            await within(peer.send_hit.wait())
            await _s4_wait_condition(
                lambda: (
                    rows("SELECT state FROM main_thread_events ORDER BY seq")[0][
                        "state"
                    ]
                    == "running"
                )
            )
            head_row = rows("SELECT * FROM main_thread_events ORDER BY seq")[0]
            head_id = head_row["id"]

            r1 = await _s4_call_message(runner1, "answer after lost steer ack")
            assert r1 == {"id": r1["id"], "attachments": 0}

            peer.fault = ("steer", "after")
            peer.fault_hit.clear()
            clock.advance(seconds=1)
            linq.inbound(2, "lost-steer-text", at=clock())
            await adapter1.poll()
            await within(peer.fault_hit.wait())
            # Runner blocks/exits on disconnect with steer still `reserved` locally.
            await within(task1)
        finally:
            stop1.set()
            if not task1.done():
                task1.cancel()
                await asyncio.gather(task1, return_exceptions=True)
        await assert_runner_closed(peer, runner1)

        steer_before = rows("SELECT * FROM main_thread_steers")
        assert len(steer_before) == 1
        assert steer_before[0]["state"] == "reserved"
        steer_did = steer_before[0]["delivery_id"]
        steer_eid = steer_before[0]["event_id"]
        assert peer.delivery_states[steer_did] == "queued"
        assert rows("SELECT * FROM main_thread_reply_releases") == []

        # Phase 2: restart fresh runner; it reconciles delivery_status=queued ->
        # state='queued' with ZERO second steer RPC and ZERO fallback send.
        main2, _service2, adapter2, _, _, runner2 = await _s4_make_stack(
            peer, path, clock=clock, linq=linq
        )
        await adapter2.poll()
        stop2 = asyncio.Event()
        task2 = asyncio.create_task(runner2.run(stop2))
        try:
            await _s4_wait_condition(
                lambda: (
                    rows("SELECT state FROM main_thread_steers")[0]["state"] == "queued"
                )
            )
            assert sum(1 for m, _ in peer.calls if m == "steer") == 1
            assert peer.sends == [head_row["delivery_id"]]
            assert rows("SELECT * FROM main_thread_reply_releases") == []

            # Deliver steer in-turn, let history record it, then crash BEFORE projection!
            peer.deliver_steer_in_turn(steer_did)
            await main2.settle_steer_delivered(steer_eid)
            pred_turn = f"delivery-{head_row['delivery_id']}"
            peer.finish_turn(
                pred_turn,
                reason="completed",
                rows_before_end=_s4_message_call_rows(
                    "call-lost",
                    "answer after lost steer ack",
                    r1,
                    turn_text="web reply",
                ),
            )
        finally:
            stop2.set()
            task2.cancel()
            await asyncio.gather(task2, return_exceptions=True)
        await assert_runner_closed(peer, runner2)

        assert rows("SELECT state FROM main_thread_steers") == [{"state": "delivered"}]
        assert rows("SELECT event_id,head_id FROM main_thread_joins") == [
            {"event_id": steer_eid, "head_id": head_id}
        ]
        assert rows("SELECT * FROM main_thread_reply_releases") == []

        # Phase 3: restart runner after delivered settlement -> projects once!
        _main3, _service3, adapter3, _, _, runner3 = await _s4_make_stack(
            peer, path, clock=clock, linq=linq
        )
        await adapter3.poll()
        await within(runner3.run(until_idle()))
        await assert_runner_closed(peer, runner3)

        assert sum(1 for m, _ in peer.calls if m == "steer") == 1
        assert peer.sends == [head_row["delivery_id"]]
        assert rows("SELECT state FROM main_thread_steers") == [{"state": "projected"}]
        assert rows("SELECT state FROM main_thread_events ORDER BY seq") == [
            {"state": "completed"},
            {"state": "completed"},
        ]
        rel_id = release_id_for_head(head_id)
        assert len(rows("SELECT * FROM main_thread_reply_releases")) == 1
        msg_snapshot = rows("SELECT id,role,text,state FROM messages ORDER BY rowid")

        # Re-run a fourth runner after simulating a lost projection ack (stale cursor=None).
        with closing(connect("agent")) as db:
            db.execute("UPDATE main_thread_runner SET cursor=NULL")
            db.commit()
        main4, _, _, _, _, runner4 = await _s4_make_stack(
            peer, path, clock=clock, linq=linq
        )
        await within(runner4.run(until_idle()))
        await assert_runner_closed(peer, runner4)
        assert (
            rows("SELECT id,role,text,state FROM messages ORDER BY rowid")
            == msg_snapshot
        )
        assert len(rows("SELECT * FROM main_thread_reply_releases")) == 1
        assert rows("SELECT * FROM main_thread_events WHERE channel='host'") == []

        # Drain: exactly one physical reply bundle on fake Linq.
        clock.advance(seconds=5)
        await adapter3.drain()
        rel_key = imessage.release_idempotency_key(rel_id)
        release_posts = [p for p in linq.multipart_posts if p[0] == rel_key]
        assert release_posts == [
            (
                rel_key,
                CHAT,
                [{"type": "text", "value": "answer after lost steer ack"}],
                None,
            )
        ]
        assert await main4.next_outbound("imessage") is None
        assert _legacy_pre_nm283_outbox_next() is None

    run_peer(tmp_path, test, MainPeer)


def test_imessage_unread_successor_waits_for_one_final_reply_release(
    tmp_path, monkeypatch
):
    """NM-283 S4 Journey 4: unread accepted steer keeps predecessor unprojected
    and cursor unadvanced after predecessor terminal; successor continuation
    calls message() with attachments inside the same logical composite turn;
    only after successor terminal do one projection, one release, and one
    multipart fake-Linq POST occur, with zero wake projection."""
    from nm_svc_agent import imessage
    from nm_svc_agent.main_thread import release_id_for_head
    from test_native_agent_imessage import CHAT, _legacy_pre_nm283_outbox_next

    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")
    artifacts = {
        "art-s": (
            {"id": "art-s", "name": "succ.png", "mime": "image/png", "size": 6},
            b"succ-1",
        )
    }
    _s4_setup_artifacts(monkeypatch, artifacts)

    async def test(peer, path):
        peer.optional = [ABORT_EXPECTED]
        peer.hold_on_send = True
        peer.texts = False
        boot = await MainThread.open()
        await open_root(peer, path, boot)

        main, _service, adapter, linq, clock, runner = await _s4_make_stack(peer, path)
        await adapter.poll()
        clock.advance(minutes=1)

        idle = _watch_idle(runner)
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        try:
            await within(runner.attached.wait())
            await within(idle.wait())

            # Start predecessor turn and call first held message().
            peer.send_hit.clear()
            head_ext = linq.inbound(1, "pred text", at=clock())
            await adapter.poll()
            clock.advance(seconds=3)
            runner.wake.set()
            await within(peer.send_hit.wait())
            await _s4_wait_condition(
                lambda: (
                    rows("SELECT state FROM main_thread_events ORDER BY seq")[0][
                        "state"
                    ]
                    == "running"
                )
            )
            head_row = rows("SELECT * FROM main_thread_events ORDER BY seq")[0]
            head_id = head_row["id"]
            r1 = await _s4_call_message(runner, "pred msg", reply_to=head_id)
            assert r1 == {"id": r1["id"], "attachments": 0}

            # Admit unread follow-up while predecessor streams; steer accepts.
            peer.steer_hit.clear()
            clock.advance(seconds=1)
            linq.inbound(2, "unread steer", at=clock())
            await adapter.poll()
            await within(peer.steer_hit.wait())
            await _s4_wait_condition(
                lambda: (
                    rows("SELECT state FROM main_thread_steers")
                    == [{"state": "queued"}]
                )
            )
            steer_row = rows("SELECT * FROM main_thread_steers")[0]

            # Emit predecessor terminal BEFORE successor starts (unread steer still queued).
            pred_turn = f"delivery-{head_row['delivery_id']}"
            peer.finish_turn(
                pred_turn,
                reason="completed",
                rows_before_end=_s4_message_call_rows(
                    "call-p1", "pred msg", r1, turn_text="pred web", thinking="t-pred"
                ),
            )
            waiting_cont = _watch_continuation(runner)
            await peer.live_terminal("agent_end")
            await within(waiting_cont.wait())

            # CRITICAL INVARIANT: head still running, cursor NOT advanced, no release, no outbox!
            assert rows(
                "SELECT state FROM main_thread_events WHERE id=?", (head_id,)
            ) == [{"state": "running"}]
            assert (await main.checkpoint())["cursor"] is None
            assert rows("SELECT * FROM main_thread_reply_releases") == []
            assert await main.next_outbound("imessage") is None
            rel_id = release_id_for_head(head_id)
            rel_key = imessage.release_idempotency_key(rel_id)
            assert not [p for p in linq.multipart_posts if p[0] == rel_key]

            # Start steer-owned successor continuation; call second held message() with media.
            owners = peer.start_successor("succ-turn-1")
            assert owners == (steer_row["delivery_id"],)
            await peer.push_live(
                "turn_start", data={"turn": 2, "turn_id": "succ-turn-1", "cause": None}
            )
            await _s4_wait_condition(
                lambda: (
                    rows(
                        "SELECT state FROM main_thread_steers WHERE event_id=?",
                        (steer_row["event_id"],),
                    )
                    == [{"state": "delivered"}]
                    and runner._composite_turn_id == pred_turn
                )
            )
            # Still open during successor execution: no release or premature projection.
            assert rows(
                "SELECT state FROM main_thread_events WHERE id=?", (head_id,)
            ) == [{"state": "running"}]
            assert rows("SELECT * FROM main_thread_reply_releases") == []
            assert await main.next_outbound("imessage") is None

            r2 = await _s4_call_message(
                runner, "succ msg", attachments=[{"artifact_id": "art-s"}]
            )
            assert r2 == {"id": r2["id"], "attachments": 1}

            # Finish successor -> ONE composite projection, ONE release, cursor advances!
            peer.finish_turn(
                "succ-turn-1",
                reason="completed",
                rows_before_end=_s4_message_call_rows(
                    "call-s1", "succ msg", r2, turn_text="succ web", thinking="t-succ"
                ),
            )
            idle.clear()
            await peer.live_terminal("agent_end")
            await within(idle.wait())

            assert (await main.checkpoint())["cursor"] == "end-succ-turn-1"
            assert rows("SELECT state FROM main_thread_events ORDER BY seq") == [
                {"state": "completed"},
                {"state": "completed"},
            ]
            assert rows("SELECT event_id,head_id FROM main_thread_joins") == [
                {"event_id": steer_row["event_id"], "head_id": head_id}
            ]
            assert rows("SELECT state,outcome FROM main_thread_steers") == [
                {"state": "projected", "outcome": "delivered"}
            ]
            # No wake projection; both user inputs and both message() calls in transcript.
            assert [
                r["id"]
                for r in rows(
                    "SELECT id FROM messages WHERE role='reasoning' ORDER BY rowid"
                )
            ] == [
                reasoning_id("root", pred_turn, 0),
                reasoning_id("root", pred_turn, 1),
            ]
            assert rows(
                "SELECT text,state FROM messages WHERE role='assistant' ORDER BY rowid"
            ) == [
                {"text": "pred web", "state": None},
                {"text": "pred msg", "state": "sent"},
                {"text": "succ web", "state": None},
                {"text": "succ msg", "state": "sent"},
                {"text": "attached succ.png", "state": "sent"},
            ]
            assert len(rows("SELECT * FROM main_thread_reply_releases")) == 1
        finally:
            stop.set()
            if not task.done():
                try:
                    await asyncio.wait_for(task, 5)
                except TimeoutError:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)

        # Drain -> single multipart POST with both texts coalesced + ordered media.
        clock.advance(seconds=5)
        await adapter.drain()
        att_id = linq.create_calls[0][0]
        release_posts = [p for p in linq.multipart_posts if p[0] == rel_key]
        assert release_posts == [
            (
                rel_key,
                CHAT,
                [
                    {"type": "text", "value": "pred msg\n\nsucc msg"},
                    {"type": "media", "attachment_id": att_id},
                ],
                head_ext,
            )
        ]
        assert await main.next_outbound("imessage") is None
        assert _legacy_pre_nm283_outbox_next() is None

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("channel", ["imessage", "web"])
@pytest.mark.parametrize(
    "timing",
    ["before_pred_end_lost_rpcs", "pred_ended_before_succ", "continuation_race"],
)
def test_imessage_stop_clears_or_settles_mapped_steers_without_successor_or_fallback(
    tmp_path, monkeypatch, channel, timing
):
    """NM-283 S4 Journey 5: parameterized iMessage conversational stop and web
    abort across (a) before predecessor terminal with lost clear_steering + lost
    conditional abort responses, (b) predecessor terminal before successor start,
    and (c) continuation-running race where clear_steering returns cleared=0 and
    conditional abort must name the mapped steer owner (not head)."""
    from nm_svc_agent import imessage
    from nm_svc_agent.main_thread import release_id_for_head
    from test_native_agent_imessage import _legacy_pre_nm283_outbox_next

    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")
    _s4_setup_artifacts(
        monkeypatch,
        {
            "stop-art": (
                {"id": "stop-art", "name": "stop.png", "mime": "image/png", "size": 3},
                b"png",
            ),
        },
    )

    async def test(peer, path):
        peer.optional = [ABORT_EXPECTED]
        peer.hold_on_send = True
        peer.auto_abort_live = True
        peer.texts = False
        boot = await MainThread.open()
        await open_root(peer, path, boot)

        main, service, adapter, linq, clock, runner = await _s4_make_stack(peer, path)
        await adapter.poll()
        clock.advance(minutes=1)

        expected_notice = "stopped" if channel == "imessage" else "stopped from web"

        async def issue_stop(active_adapter, active_service, steer_event_id):
            if channel == "imessage":
                clock.advance(seconds=1)
                linq.inbound(99, "stop", at=clock())
                await active_adapter.poll()
            else:
                # Web stop via hidden `steering` source maps to logical head!
                assert await active_service.abort(steer_event_id, channel="web")

        idle = _watch_idle(runner)
        waiting_cont = _watch_continuation(runner)
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        try:
            await within(runner.attached.wait())
            await within(idle.wait())

            # Start head, make one held message() call, accept one unread steer.
            peer.send_hit.clear()
            linq.inbound(1, "head-stop", at=clock())
            await adapter.poll()
            clock.advance(seconds=3)
            runner.wake.set()
            await within(peer.send_hit.wait())
            await _s4_wait_condition(
                lambda: (
                    rows("SELECT state FROM main_thread_events ORDER BY seq")[0][
                        "state"
                    ]
                    == "running"
                )
            )
            head_row = rows("SELECT * FROM main_thread_events ORDER BY seq")[0]
            head_id = head_row["id"]
            pred_turn = f"delivery-{head_row['delivery_id']}"
            held_receipt = await _s4_call_message(
                runner,
                "must never be released",
                reply_to=head_id,
                attachments=[{"artifact_id": "stop-art"}],
            )
            assert held_receipt == {"id": held_receipt["id"], "attachments": 1}
            assert await main.next_outbound("imessage") is None

            peer.steer_hit.clear()
            clock.advance(seconds=1)
            linq.inbound(2, "hidden-steering-text", at=clock())
            await adapter.poll()
            await within(peer.steer_hit.wait())
            await _s4_wait_condition(
                lambda: (
                    rows("SELECT state FROM main_thread_steers")
                    == [{"state": "queued"}]
                )
            )
            steer_row = rows("SELECT * FROM main_thread_steers")[0]
            steer_eid = steer_row["event_id"]
            steer_did = steer_row["delivery_id"]
            assert rows(
                "SELECT state FROM main_thread_events WHERE id=?", (steer_eid,)
            ) == [{"state": "steering"}]

            if timing == "before_pred_end_lost_rpcs":
                # Lose clear_steering response AFTER peer clears the queued steer.
                peer.fault = ("clear_steering", "after")
                peer.fault_hit.clear()
                await issue_stop(adapter, service, steer_eid)
                await within(peer.fault_hit.wait())
                await within(task)
            elif timing == "pred_ended_before_succ":
                # Predecessor ends completed while unread steer stays queued.
                peer.finish_turn(
                    pred_turn,
                    reason="completed",
                    rows_before_end=_s4_message_call_rows(
                        "call-held", "must never be released", held_receipt
                    ),
                )
                waiting_cont.clear()
                await peer.live_terminal("agent_end")
                await within(waiting_cont.wait())
                # Now request stop before any successor starts!
                idle.clear()
                await issue_stop(adapter, service, steer_eid)
                await within(idle.wait())
            else:
                # The clear reaches the peer with a queued steer; delivery wins
                # immediately before the peer attempts to remove it.
                def delivery_wins_clear():
                    peer.finish_turn(
                        pred_turn,
                        reason="completed",
                        rows_before_end=_s4_message_call_rows(
                            "call-held", "must never be released", held_receipt
                        ),
                    )
                    assert peer.start_successor("succ-race-1") == (steer_did,)

                peer.on_clear_steering = delivery_wins_clear
                peer.fault = ("abort", "after")
                peer.fault_hit.clear()
                await issue_stop(adapter, service, steer_eid)
                await within(peer.fault_hit.wait())
                await within(task)
        finally:
            stop.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)

        if timing == "before_pred_end_lost_rpcs":
            # Restart after lost clear_steering; now lose conditional abort response too!
            peer.fault = ("abort", "after")
            peer.fault_hit.clear()
            _, _, _, _, _, runner2 = await _s4_make_stack(
                peer, path, clock=clock, linq=linq
            )
            await within(runner2.run(until_idle()))
            await assert_runner_closed(peer, runner2)
            assert peer.aborted_deliveries == [head_row["delivery_id"]]

            # Final restart reconciles aborted predecessor terminal cleanly.
            _, _, _, _, _, runner3 = await _s4_make_stack(
                peer, path, clock=clock, linq=linq
            )
            await within(runner3.run(until_idle()))
            await assert_runner_closed(peer, runner3)
        elif timing == "continuation_race":
            # Conditional abort MUST have named the mapped steer owner, NEVER head!
            assert peer.aborted_deliveries == [steer_did]
            assert head_row["delivery_id"] not in peer.aborted_deliveries
            # Restart reconciles aborted continuation terminal cleanly.
            _, _, _, _, _, runner2 = await _s4_make_stack(
                peer, path, clock=clock, linq=linq
            )
            await within(runner2.run(until_idle()))
            await assert_runner_closed(peer, runner2)

        # Verify wire ordering & per-ID status checks.
        methods = [m for m, _ in peer.calls]
        clear_index = methods.index("clear_steering")
        assert peer.calls[clear_index] == ("clear_steering", {})
        assert peer.clear_counts == [0 if timing == "continuation_race" else 1]
        assert ("delivery_status", {"delivery_id": steer_did}) in peer.calls[
            clear_index + 1 :
        ]
        if "abort" in methods:
            assert clear_index < methods.index("abort")
        if timing == "continuation_race":
            abort_params = [p for m, p in peer.calls if m == "abort"]
            assert abort_params == [
                {"scope": "foreground", "expected_delivery_id": steer_did}
            ]

        # Durable state assertions: head & mapped source both cancelled/user_stop/requester.
        assert peer.sends == [head_row["delivery_id"]], "zero fallback send"
        assert rows("SELECT * FROM main_thread_aborts") == []
        for eid in (head_id, steer_eid):
            assert rows("SELECT state FROM main_thread_events WHERE id=?", (eid,)) == [
                {"state": "cancelled"}
            ]
            assert rows(
                "SELECT reason,requested_by FROM main_thread_terminals WHERE event_id=?",
                (eid,),
            ) == [{"reason": "user_stop", "requested_by": channel}]

        if timing == "continuation_race":
            assert rows("SELECT event_id,head_id FROM main_thread_joins") == [
                {"event_id": steer_eid, "head_id": head_id}
            ]
            assert rows("SELECT state FROM main_thread_steers") == [
                {"state": "projected"}
            ]
        else:
            assert rows("SELECT * FROM main_thread_joins") == []
            assert rows("SELECT state FROM main_thread_steers") == [
                {"state": "cancelled"}
            ]

        # Held reply release dropped & atomically acknowledged with source messages.
        rel_id = release_id_for_head(head_id)
        rel_row = rows(
            "SELECT * FROM main_thread_reply_releases WHERE id=?", (rel_id,)
        )[0]
        assert rel_row["outcome"] == "dropped" and rel_row["acknowledged_at"]
        assert rows(
            "SELECT acknowledged_at FROM main_thread_messages WHERE id=?",
            (held_receipt["id"],),
        ) == [{"acknowledged_at": rel_row["acknowledged_at"]}]

        assert rows(
            "SELECT acknowledged_at FROM main_thread_message_media WHERE message_id=?",
            (held_receipt["id"],),
        ) == [{"acknowledged_at": rel_row["acknowledged_at"]}]
        assert rows("SELECT * FROM imessage_release_media") == []
        assert linq.create_calls == []

        # Drain: fixed stop notice sent byte-for-byte; held reply NEVER posted!
        clock.advance(seconds=5)
        await adapter.drain()
        rel_key = imessage.release_idempotency_key(rel_id)
        assert not [p for p in linq.multipart_posts if p[0] == rel_key]
        stop_posts = [
            p
            for p in linq.multipart_posts
            if p[2] == [{"type": "text", "value": expected_notice}]
        ]
        assert len(stop_posts) == 1
        assert await main.next_outbound("imessage") is None
        assert _legacy_pre_nm283_outbox_next() is None

        # Replay cursor advanced past the chain: another restart is a clean no-op.
        cursor_done = (await main.checkpoint())["cursor"]
        assert cursor_done is not None
        _, _, _, _, _, runner_final = await _s4_make_stack(
            peer, path, clock=clock, linq=linq
        )
        await within(runner_final.run(until_idle()))
        await assert_runner_closed(peer, runner_final)
        assert (await main.checkpoint())["cursor"] == cursor_done
        assert peer.sends == [head_row["delivery_id"]]

    run_peer(tmp_path, test, MainPeer)


def test_imessage_release_restart_after_upload_and_lost_final_post_is_exactly_once(
    tmp_path, monkeypatch
):
    """NM-283 S4 Journeys 10 & 11: real MainPeer + MultipartFakeLinq end-to-end
    release with multiple media: restart after media 1 uploads skips re-upload,
    lost final POST response retries byte-identical body with same stable key
    (1 unique Linq message), permanent sibling failure sends surviving media
    with one host notice, and all-media failure still sends coalesced text."""
    from nm_svc_agent import imessage
    from nm_svc_agent.main_thread import release_id_for_head
    from test_native_agent_imessage import (
        CHAT,
        _legacy_pre_nm283_outbox_next,
        error,
        notices,
    )

    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")
    artifacts = {
        "art-1": (
            {"id": "art-1", "name": "one.png", "mime": "image/png", "size": 5},
            b"one-1",
        ),
        "art-2": (
            {"id": "art-2", "name": "two.pdf", "mime": "application/pdf", "size": 5},
            b"two-2",
        ),
        "art-3": (
            {"id": "art-3", "name": "three.png", "mime": "image/png", "size": 7},
            b"three-3",
        ),
    }
    _s4_setup_artifacts(monkeypatch, artifacts)

    async def test(peer, path):
        peer.optional = [ABORT_EXPECTED]
        peer.hold_on_send = True
        peer.texts = False
        boot = await MainThread.open()
        await open_root(peer, path, boot)

        main, _service, adapter, linq, clock, runner = await _s4_make_stack(peer, path)
        await adapter.poll()
        clock.advance(minutes=1)

        idle = _watch_idle(runner)
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        try:
            await within(runner.attached.wait())
            await within(idle.wait())

            # Turn 1: two held message() calls with 2 media -> release -> restart mid-upload + lost POST.
            peer.send_hit.clear()
            head1_ext = linq.inbound(1, "send files", at=clock())
            await adapter.poll()
            clock.advance(seconds=3)
            runner.wake.set()
            await within(peer.send_hit.wait())
            await _s4_wait_condition(
                lambda: (
                    rows("SELECT state FROM main_thread_events ORDER BY seq")[0][
                        "state"
                    ]
                    == "running"
                )
            )
            head1 = rows("SELECT * FROM main_thread_events ORDER BY seq")[0]
            m1 = await _s4_call_message(
                runner,
                "alpha",
                reply_to=head1["id"],
                attachments=[{"artifact_id": "art-1"}],
            )
            m2 = await _s4_call_message(
                runner, "beta", attachments=[{"artifact_id": "art-2"}]
            )
            t1 = f"delivery-{head1['delivery_id']}"
            peer.finish_turn(
                t1,
                reason="completed",
                rows_before_end=[
                    *_s4_message_call_rows("c1", "alpha", m1),
                    *_s4_message_call_rows("c2", "beta", m2),
                ],
            )
            idle.clear()
            await peer.live_terminal("agent_end")
            await within(idle.wait())

            # Media 1 PUT succeeds, media 2 PUT fails transiently -> wait.
            linq.put_errors = [(200, b""), (503, b"")]
            await adapter.drain()
            assert len(linq.create_calls) == 2
            att1_id, att2_orphan = linq.create_calls[0][0], linq.create_calls[1][0]
            rel1_id = release_id_for_head(head1["id"])
            rel1_key = imessage.release_idempotency_key(rel1_id)
            assert not [p for p in linq.multipart_posts if p[0] == rel1_key]
            assert rows(
                "SELECT phase FROM imessage_release_media WHERE release_id=? ORDER BY rowid",
                (rel1_id,),
            ) == [{"phase": "uploaded"}, {"phase": "created"}]

            # Restart adapter: media 1 NOT recreated/re-uploaded; media 2 replaced;
            # then LOSE final POST responses AFTER fake Linq accepts!
            _, _, adapter2, _, _, _ = await _s4_make_stack(
                peer, path, clock=clock, linq=linq
            )
            clock.advance(minutes=1)
            await adapter2.poll()
            linq.lose_post_responses = imessage.RETRIES + 1
            await adapter2.drain()
            assert len(linq.create_calls) == 3
            att2_new = linq.create_calls[2][0]
            assert linq.put_calls == [(att2_new, b"two-2")]
            assert rel1_key in linq.multipart_sent
            assert rows(
                "SELECT acknowledged_at FROM main_thread_reply_releases WHERE id=?",
                (rel1_id,),
            ) == [{"acknowledged_at": None}]

            # Restart adapter AGAIN after lost POST: zero new uploads, byte-identical POST!
            _, _, adapter3, _, _, _ = await _s4_make_stack(
                peer, path, clock=clock, linq=linq
            )
            clock.advance(minutes=1)
            await adapter3.poll()
            await adapter3.drain()
            assert len(linq.create_calls) == 3
            assert len(linq.put_calls) == 1
            rel1_posts = [p for p in linq.multipart_posts if p[0] == rel1_key]
            assert len(rel1_posts) == imessage.RETRIES + 2
            assert all(p == rel1_posts[0] for p in rel1_posts)
            assert rel1_posts[0] == (
                rel1_key,
                CHAT,
                [
                    {"type": "text", "value": "alpha\n\nbeta"},
                    {"type": "media", "attachment_id": att1_id},
                    {"type": "media", "attachment_id": att2_new},
                ],
                head1_ext,
            )
            assert len(linq.multipart_sent) == 1
            assert rows("SELECT * FROM imessage_release_media") == []
            # Orphaned attachment from the interrupted `created` phase was swept
            # on restart; the two sent attachments wait in trash for DELETE_AFTER_SEND.
            assert att2_orphan in linq.delete_calls
            assert {
                r["attachment_id"]
                for r in rows("SELECT attachment_id FROM imessage_attachment_trash")
            } == {att1_id, att2_new}
            assert await main.next_outbound("imessage") is None
            assert _legacy_pre_nm283_outbox_next() is None

            # Turn 2: permanent failure on middle medium (art-2 removed before drain) ->
            # sends text + art-1 + art-3 in source order + one host notice.
            peer.send_hit.clear()
            clock.advance(minutes=1)
            linq.inbound(2, "three files", at=clock())
            await adapter3.poll()
            clock.advance(seconds=3)
            runner.wake.set()
            await within(peer.send_hit.wait())
            await _s4_wait_condition(
                lambda: (
                    rows("SELECT state FROM main_thread_events ORDER BY seq")[-1][
                        "state"
                    ]
                    == "running"
                )
            )
            head2 = rows("SELECT * FROM main_thread_events ORDER BY seq")[-1]
            m3 = await _s4_call_message(
                runner,
                "partial media",
                attachments=[
                    {"artifact_id": "art-1"},
                    {"artifact_id": "art-2"},
                    {"artifact_id": "art-3"},
                ],
            )
            t2 = f"delivery-{head2['delivery_id']}"
            peer.finish_turn(
                t2,
                reason="completed",
                rows_before_end=_s4_message_call_rows("c3", "partial media", m3),
            )
            idle.clear()
            await peer.live_terminal("agent_end")
            await within(idle.wait())

            # Remove art-2 before upload -> permanent artifact_gone for medium 2 only.
            saved_art2 = artifacts.pop("art-2")
            clock.advance(seconds=5)
            await adapter3.drain()
            artifacts["art-2"] = saved_art2

            rel2_id = release_id_for_head(head2["id"])
            rel2_key = imessage.release_idempotency_key(rel2_id)
            rel2_posts = [p for p in linq.multipart_posts if p[0] == rel2_key]
            att_h2_1, att_h2_3 = linq.create_calls[3][0], linq.create_calls[4][0]
            assert rel2_posts == [
                (
                    rel2_key,
                    CHAT,
                    [
                        {"type": "text", "value": "partial media"},
                        {"type": "media", "attachment_id": att_h2_1},
                        {"type": "media", "attachment_id": att_h2_3},
                    ],
                    None,
                )
            ]
            assert notices() == ["imessage delivery failed: partial media"]

            # Turn 3: all media permanently fail (400 UNDELIVERABLE) -> text still sent!
            peer.send_hit.clear()
            clock.advance(minutes=1)
            linq.inbound(3, "all fail", at=clock())
            await adapter3.poll()
            clock.advance(seconds=3)
            runner.wake.set()
            await within(peer.send_hit.wait())
            await _s4_wait_condition(
                lambda: (
                    rows("SELECT state FROM main_thread_events ORDER BY seq")[-1][
                        "state"
                    ]
                    == "running"
                )
            )
            head3 = rows("SELECT * FROM main_thread_events ORDER BY seq")[-1]
            m4 = await _s4_call_message(
                runner, "text still goes", attachments=[{"artifact_id": "art-1"}]
            )
            t3 = f"delivery-{head3['delivery_id']}"
            peer.finish_turn(
                t3,
                reason="completed",
                rows_before_end=_s4_message_call_rows("c4", "text still goes", m4),
            )
            idle.clear()
            await peer.live_terminal("agent_end")
            await within(idle.wait())

            linq.put_errors = [(400, error(400, 1004))]
            clock.advance(seconds=5)
            await adapter3.drain()
            rel3_id = release_id_for_head(head3["id"])
            rel3_key = imessage.release_idempotency_key(rel3_id)
            rel3_posts = [p for p in linq.multipart_posts if p[0] == rel3_key]
            assert rel3_posts == [
                (rel3_key, CHAT, [{"type": "text", "value": "text still goes"}], None)
            ]
            assert await main.next_outbound("imessage") is None
            assert _legacy_pre_nm283_outbox_next() is None
        finally:
            stop.set()
            if not task.done():
                try:
                    await asyncio.wait_for(task, 5)
                except TimeoutError:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)

    run_peer(tmp_path, test, MainPeer)


def test_imessage_composite_forgot_to_reply_notice_is_once(tmp_path, monkeypatch):
    """NM-283 S4: a composite burst (claim-joined + steered unread successor)
    that makes zero message() calls enqueues exactly ONE forgot-to-reply host
    notice keyed by notice:<head_id>, never for joined/steered sources; and a
    composite burst that calls message() only in the successor gets zero notice."""
    from nm_svc_agent import imessage
    from nm_svc_agent.main_thread import release_id_for_head
    from test_native_agent_imessage import CHAT, _legacy_pre_nm283_outbox_next

    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")

    async def test(peer, path):
        peer.optional = [ABORT_EXPECTED]
        peer.hold_on_send = True
        peer.texts = False
        boot = await MainThread.open()
        await open_root(peer, path, boot)

        main, _service, adapter, linq, clock, runner = await _s4_make_stack(peer, path)
        await adapter.poll()
        clock.advance(minutes=1)

        idle = _watch_idle(runner)
        waiting_cont = _watch_continuation(runner)
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        try:
            await within(runner.attached.wait())
            await within(idle.wait())

            # Composite burst 1: head + claim-joined + unread-steer successor, ZERO message() calls.
            peer.send_hit.clear()
            linq.inbound(1, "silent-head", at=clock())
            await adapter.poll()
            clock.advance(seconds=1)
            linq.inbound(2, "silent-joined", at=clock())
            await adapter.poll()
            clock.advance(seconds=3)
            runner.wake.set()
            await within(peer.send_hit.wait())
            await _s4_wait_condition(
                lambda: (
                    rows("SELECT state FROM main_thread_events ORDER BY seq")[0][
                        "state"
                    ]
                    == "running"
                )
            )
            ev_head, ev_join = rows("SELECT * FROM main_thread_events ORDER BY seq")

            # Steer third text while head runs.
            peer.steer_hit.clear()
            clock.advance(seconds=1)
            linq.inbound(3, "silent-steered", at=clock())
            await adapter.poll()
            await within(peer.steer_hit.wait())
            await _s4_wait_condition(
                lambda: (
                    rows("SELECT state FROM main_thread_steers")
                    == [{"state": "queued"}]
                )
            )
            steer_row = rows("SELECT * FROM main_thread_steers")[0]

            # Finish predecessor silently -> still held open, zero notice yet!
            pred_turn = f"delivery-{ev_head['delivery_id']}"
            peer.finish_turn(
                pred_turn,
                reason="completed",
                rows_before_end=[main_reply(pred_turn, "pred web only")],
            )
            waiting_cont.clear()
            await peer.live_terminal("agent_end")
            await within(waiting_cont.wait())
            assert rows("SELECT * FROM main_thread_events WHERE channel='host'") == []

            # Start and finish successor silently -> ONE notice:<head_id> queued & dispatched!
            peer.start_successor("succ-silent")
            await peer.push_live(
                "turn_start", data={"turn": 2, "turn_id": "succ-silent", "cause": None}
            )
            await _s4_wait_condition(
                lambda: (
                    rows(
                        "SELECT state FROM main_thread_steers WHERE event_id=?",
                        (steer_row["event_id"],),
                    )
                    == [{"state": "delivered"}]
                    and runner._composite_turn_id == pred_turn
                )
            )
            peer.finish_turn(
                "succ-silent",
                reason="completed",
                rows_before_end=[main_reply("succ-silent", "succ web only")],
            )
            # Let the reminder host turn finish silently too (auto-complete).
            peer.hold_on_send = False
            idle.clear()
            await peer.live_terminal("agent_end")
            await within(idle.wait())

            host_rows = rows(
                "SELECT id,external_message_id,state FROM main_thread_events WHERE channel='host'"
            )
            assert len(host_rows) == 1
            assert host_rows[0]["external_message_id"] == f"notice:{ev_head['id']}"
            assert host_rows[0]["state"] == "completed"
            for eid in (ev_head["id"], ev_join["id"], steer_row["event_id"]):
                assert rows(
                    "SELECT state FROM main_thread_events WHERE id=?", (eid,)
                ) == [{"state": "completed"}]
                assert rows(
                    "SELECT reason FROM main_thread_terminals WHERE event_id=?", (eid,)
                ) == [{"reason": "completed"}]
            assert rows("SELECT text FROM messages WHERE role='notice'") == [
                {
                    "text": "the reminder turn ended without a message; nothing was texted"
                }
            ]
            assert rows("SELECT * FROM main_thread_reply_releases") == []

            # Composite burst 2: predecessor silent, successor calls message() -> ZERO notice!
            peer.hold_on_send = True
            peer.send_hit.clear()
            clock.advance(minutes=1)
            linq.inbound(4, "head-2", at=clock())
            await adapter.poll()
            clock.advance(seconds=3)
            runner.wake.set()
            await within(peer.send_hit.wait())
            await _s4_wait_condition(
                lambda: (
                    rows(
                        "SELECT state FROM main_thread_events WHERE channel='imessage' ORDER BY seq"
                    )[-1]["state"]
                    == "running"
                )
            )
            head2 = rows(
                "SELECT * FROM main_thread_events WHERE channel='imessage' ORDER BY seq"
            )[-1]
            peer.steer_hit.clear()
            clock.advance(seconds=1)
            linq.inbound(5, "steer-2", at=clock())
            await adapter.poll()
            await within(peer.steer_hit.wait())
            await _s4_wait_condition(
                lambda: (
                    rows(
                        "SELECT state FROM main_thread_steers WHERE head_id=?",
                        (head2["id"],),
                    )
                    == [{"state": "queued"}]
                )
            )
            pred2 = f"delivery-{head2['delivery_id']}"
            peer.finish_turn(
                pred2,
                reason="completed",
                rows_before_end=[main_reply(pred2, "waiting")],
            )
            waiting_cont.clear()
            await peer.live_terminal("agent_end")
            await within(waiting_cont.wait())

            peer.start_successor("succ-2")
            await peer.push_live(
                "turn_start", data={"turn": 2, "turn_id": "succ-2", "cause": None}
            )
            await _s4_wait_condition(
                lambda: (
                    rows(
                        "SELECT state FROM main_thread_steers WHERE head_id=?",
                        (head2["id"],),
                    )
                    == [{"state": "delivered"}]
                    and runner._composite_turn_id == pred2
                )
            )
            rec2 = await _s4_call_message(runner, "replied in successor")
            peer.finish_turn(
                "succ-2",
                reason="completed",
                rows_before_end=_s4_message_call_rows(
                    "c-succ-2", "replied in successor", rec2
                ),
            )
            idle.clear()
            await peer.live_terminal("agent_end")
            await within(idle.wait())

            # Still only the 1 notice from burst 1; zero notice for burst 2!
            assert (
                len(rows("SELECT id FROM main_thread_events WHERE channel='host'")) == 1
            )
            clock.advance(seconds=5)
            await adapter.drain()
            rel2_key = imessage.release_idempotency_key(
                release_id_for_head(head2["id"])
            )
            assert [p for p in linq.multipart_posts if p[0] == rel2_key] == [
                (
                    rel2_key,
                    CHAT,
                    [{"type": "text", "value": "replied in successor"}],
                    None,
                )
            ]
            assert await main.next_outbound("imessage") is None
            assert _legacy_pre_nm283_outbox_next() is None
        finally:
            stop.set()
            if not task.done():
                try:
                    await asyncio.wait_for(task, 5)
                except TimeoutError:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, runner)

    run_peer(tmp_path, test, MainPeer)


def test_history_paging_stops_when_cursor_is_on_newest_page(tmp_path):
    """Cursor on the newest joined page needs zero continuation RPCs both when
    idle and when a new turn shares that page."""

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        receipts = [
            await main.enqueue(inbound(f"t-{i}", stamp=i, channel="web"))
            for i in range(4)
        ]
        await runner_for(main, path).run(until_idle())
        last_cursor = (await main.checkpoint())["cursor"]
        assert last_cursor == f"end-delivery-{receipts[-1].delivery_id}"

        # 1. Idle re-replay: cursor is on the newest page -> 0 continuations.
        peer.calls.clear()
        await runner_for(main, path).run(until_idle())
        assert [c for c in peer.calls if c[0] == "session_history"] == []
        assert (await main.checkpoint())["cursor"] == last_cursor
        assert len(rows("SELECT id FROM messages")) == 8

        # 2. A 1-row interrupted turn shares the newest 2-row page with cursor.
        fifth = await main.enqueue(inbound("t-4", stamp=4, channel="web"))
        claimed = await main.claim_next()
        assert claimed.id == fifth.id
        await main.transition(fifth.id, "running")
        peer.delivered.add(fifth.delivery_id)
        peer.delivery_states[fifth.delivery_id] = "delivered"
        peer.history.extend(delivery_rows("delivery-5", fifth.delivery_id))

        peer.calls.clear()
        await runner_for(main, path).run(until_idle())
        assert [c for c in peer.calls if c[0] == "session_history"] == []
        assert (await main.checkpoint())["cursor"] == "delivery-5"
        assert rows(
            "SELECT reason FROM main_thread_terminals WHERE event_id=?", (fifth.id,)
        ) == [{"reason": "interrupted"}]

    run_peer(tmp_path, test, MainPeer)


def test_history_paging_stops_on_one_older_page_with_cursor(tmp_path):
    """When cursor sits on the first older page, paging fetches that one
    continuation page with history_validator and never walks earlier pages."""

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        for i in range(4):
            await main.enqueue(inbound(f"old-{i}", stamp=i, channel="web"))
        await runner_for(main, path).run(until_idle())
        assert len(peer.history) == 12

        fifth = await main.enqueue(inbound("new-4", stamp=4, channel="web"))
        peer.calls.clear()
        await runner_for(main, path).run(until_idle())

        # Only the replay after turn 5 completes needs 1 continuation page
        # (before=13 returns indices [11:13] containing prior cursor at 11).
        cont_calls = [
            params for method, params in peer.calls if method == "session_history"
        ]
        assert len(cont_calls) == 1
        assert cont_calls[0]["before"] == 13
        assert cont_calls[0]["history_validator"]["end"] == 15
        assert (await main.checkpoint())[
            "cursor"
        ] == f"end-delivery-{fifth.delivery_id}"
        assert (await main.checkpoint())["block"] is None
        assert len(rows("SELECT id FROM messages")) == 10

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize("cursor_case", ["null", "absent"])
def test_history_paging_falls_back_to_beginning_for_absent_or_null_cursor(
    tmp_path, cursor_case
):
    """Null or absent cursor falls back to full backward paging to the start
    and projects missing turns without duplicating already-projected ones."""

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        for i in range(3):
            await main.enqueue(inbound(f"base-{i}", stamp=i, channel="web"))
        await runner_for(main, path).run(until_idle())
        assert len(peer.history) == 9

        # Add a 4th completed turn directly in peer history (simulating lost
        # projection) and reset or corrupt the durable cursor.
        fourth = await main.enqueue(inbound("base-3", stamp=3, channel="web"))
        claimed = await main.claim_next()
        assert claimed.id == fourth.id
        await main.transition(fourth.id, "running")
        peer.delivered.add(fourth.delivery_id)
        peer.delivery_states[fourth.delivery_id] = "delivered"
        turn4 = f"delivery-{fourth.delivery_id}"
        peer.history.extend(
            [
                *delivery_rows(turn4, fourth.delivery_id),
                main_reply(turn4, "reply 3"),
                main_end(turn4),
            ]
        )
        assert len(peer.history) == 12

        with closing(connect("agent")) as db:
            db.execute(
                "UPDATE main_thread_runner SET cursor=?",
                (None if cursor_case == "null" else "missing-cursor-id",),
            )
            db.commit()

        peer.calls.clear()
        await runner_for(main, path).run(until_idle())

        cont_befores = [
            params["before"]
            for method, params in peer.calls
            if method == "session_history"
        ]
        # 12 rows at 2/page => joined [10:12], then full walk [10, 8, 6, 4, 2].
        assert cont_befores == [10, 8, 6, 4, 2]
        assert (await main.checkpoint())["cursor"] == f"end-{turn4}"
        assert (await main.checkpoint())["block"] is None
        assert rows(
            "SELECT reason FROM main_thread_terminals WHERE event_id=?", (fourth.id,)
        ) == [{"reason": "completed"}]
        # 4 user + 4 assistant rows, zero duplicates.
        assert len(rows("SELECT id FROM messages")) == 8

    run_peer(tmp_path, test, MainPeer)


def test_history_paging_overlap_page_splits_prior_tool_turn_without_false_block(
    tmp_path,
):
    """Stopping on an overlap page that contains a prior projected turn's
    tool_result + served_turn_end (cursor) without its earlier tool_use must
    not raise unmatched history tool result and must project the next turn."""

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)

        first = await main.enqueue(inbound("tool-1", stamp=0, channel="web"))
        await main.claim_next()
        await main.transition(first.id, "running")
        peer.delivered.add(first.delivery_id)
        peer.delivery_states[first.delivery_id] = "delivered"
        t1 = f"delivery-{first.delivery_id}"
        peer.history.extend(
            [
                *delivery_rows(t1, first.delivery_id),
                tool_use("c1"),
                tool_result("c1"),
                main_end(t1),
            ]
        )
        await runner_for(main, path).run(until_idle())
        assert (await main.checkpoint())["cursor"] == f"end-{t1}"

        # Turn 2 has 4 rows so total length is 8: pages are [6:8], [4:6],
        # and overlap page [2:4] = [tool_result("c1"), end-t1] (missing tool_use c1).
        second = await main.enqueue(inbound("tool-2", stamp=1, channel="web"))
        claimed2 = await main.claim_next()
        assert claimed2.id == second.id
        await main.transition(second.id, "running")
        peer.delivered.add(second.delivery_id)
        peer.delivery_states[second.delivery_id] = "delivered"
        t2 = f"delivery-{second.delivery_id}"
        peer.history.extend(
            [
                *delivery_rows(t2, second.delivery_id),
                {
                    "id": f"reply-{t2}",
                    "role": "assistant",
                    "content": [
                        tool_use("c2")["content"][0],
                        {"type": "text", "text": "done 2"},
                    ],
                },
                tool_result("c2"),
                main_end(t2),
            ]
        )

        peer.calls.clear()
        await runner_for(main, path).run(until_idle())

        cont_befores = [
            params["before"]
            for method, params in peer.calls
            if method == "session_history"
        ]
        # Stops at [2:4]; never requests before=2 ([0:2] containing tool_use c1).
        assert cont_befores == [6, 4]
        assert (await main.checkpoint())["block"] is None
        assert (await main.checkpoint())["cursor"] == f"end-{t2}"
        assert rows(
            "SELECT reason FROM main_thread_terminals WHERE event_id=?", (second.id,)
        ) == [{"reason": "completed"}]
        tool_names = [
            json.loads(r["tool"])["name"]
            for r in rows("SELECT tool FROM messages WHERE role='tool' ORDER BY rowid")
        ]
        assert tool_names == ["bash", "bash"]

    run_peer(tmp_path, test, MainPeer)


def test_history_paging_overlap_page_splits_interrupted_cursor_without_event_loss(
    tmp_path,
):
    """When cursor points to the last row of an interrupted turn (not a
    served_turn_end) and the overlap page drops that interrupted turn's user
    opener, the subsequent turn must still be projected with no event loss."""

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)

        first = await main.enqueue(inbound("crash-1", stamp=0, channel="web"))
        await main.claim_next()
        await main.transition(first.id, "running")
        peer.delivered.add(first.delivery_id)
        peer.delivery_states[first.delivery_id] = "delivered"
        t1 = f"delivery-{first.delivery_id}"
        # 2 rows, no served_turn_end -> projected interrupted with cursor=reply-t1.
        peer.history.extend(
            [*delivery_rows(t1, first.delivery_id), main_reply(t1, "partial 1")]
        )
        await runner_for(main, path).run(until_idle())
        assert (await main.checkpoint())["cursor"] == f"reply-{t1}"

        # Turn 2 adds 3 rows -> total 5: joined [3:5], overlap [1:3] = [reply-t1, user-2].
        # index 0 (user-1) is never fetched.
        second = await main.enqueue(inbound("after-crash", stamp=1, channel="web"))
        peer.calls.clear()
        await runner_for(main, path).run(until_idle())

        cont_befores = [
            params["before"]
            for method, params in peer.calls
            if method == "session_history"
        ]
        # Stops at [1:3]; never requests before=1 ([0:1] containing user-1).
        assert cont_befores == [3]
        assert (await main.checkpoint())["block"] is None
        assert (await main.checkpoint())[
            "cursor"
        ] == f"end-delivery-{second.delivery_id}"
        assert rows(
            "SELECT reason FROM main_thread_terminals WHERE event_id=?", (second.id,)
        ) == [{"reason": "completed"}]
        replies = [
            r["text"]
            for r in rows(
                "SELECT text FROM messages WHERE role='assistant' AND state IS NULL ORDER BY rowid"
            )
        ]
        assert replies == ["partial 1", "input after-crash"]

    run_peer(tmp_path, test, MainPeer)


def test_history_paging_multipage_turn_after_cursor_skips_older_pages(tmp_path):
    """A turn spanning multiple pages after cursor fetches all of its own pages
    plus the overlap page containing cursor, while skipping earlier turns."""

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        for i in range(4):
            await main.enqueue(inbound(f"prior-{i}", stamp=i, channel="web"))
        await runner_for(main, path).run(until_idle())
        assert len(peer.history) == 12

        fifth = await main.enqueue(inbound("multi-page", stamp=4, channel="web"))
        await main.claim_next()
        await main.transition(fifth.id, "running")
        peer.delivered.add(fifth.delivery_id)
        peer.delivery_states[fifth.delivery_id] = "delivered"
        t5 = f"delivery-{fifth.delivery_id}"
        peer.history.extend(
            [
                *delivery_rows(t5, fifth.delivery_id),
                tool_use("c-mp"),
                tool_result("c-mp"),
                main_reply(f"{t5}-a", "part one"),
                main_reply(f"{t5}-b", "part two"),
                main_end(t5),
            ]
        )
        assert len(peer.history) == 18

        peer.calls.clear()
        await runner_for(main, path).run(until_idle())

        cont_befores = [
            params["before"]
            for method, params in peer.calls
            if method == "session_history"
        ]
        # joined [16:18], then [14:16], [12:14], [10:12] (contains cursor at 11).
        # Older pages [8:10]..[0:2] are never requested.
        assert cont_befores == [16, 14, 12]
        assert (await main.checkpoint())["block"] is None
        assert (await main.checkpoint())["cursor"] == f"end-{t5}"
        replies = [
            r["text"]
            for r in rows(
                "SELECT text FROM messages WHERE role='assistant' AND state IS NULL ORDER BY rowid"
            )
        ]
        assert replies[-2:] == ["part one", "part two"]
        assert len(rows("SELECT id FROM messages WHERE role='tool'")) == 1

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize(
    "fault_kind", ["duplicate_identity", "non_decreasing_before", "negative_before"]
)
def test_history_paging_overlap_page_still_fails_closed_on_invalid_page(
    tmp_path, fault_kind
):
    """The stopping overlap page that contains cursor must still undergo full
    duplicate-identity and strictly-decreasing next_before validation."""

    class CorruptOverlapPeer(MainPeer):
        def __init__(self):
            super().__init__()
            self.corrupt = None

        def apply(self, method, params):
            result = super().apply(method, params)
            if method == "session_history" and self.corrupt is not None:
                body = result["result"]
                if self.corrupt == "duplicate_identity":
                    # Repeat the newest row's id on the overlap page alongside cursor.
                    body["messages"] = [
                        body["messages"][0],
                        {**body["messages"][1], "id": self.history[-1]["id"]},
                    ]
                elif self.corrupt == "non_decreasing_before":
                    body["next_before"] = params["before"]
                elif self.corrupt == "negative_before":
                    body["next_before"] = -1
            return result

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        for i in range(3):
            await main.enqueue(inbound(f"ok-{i}", stamp=i, channel="web"))
        await runner_for(main, path).run(until_idle())
        prior_cursor = (await main.checkpoint())["cursor"]

        fourth = await main.enqueue(inbound("bad-overlap", stamp=3, channel="web"))
        await main.claim_next()
        await main.transition(fourth.id, "running")
        peer.delivered.add(fourth.delivery_id)
        peer.delivery_states[fourth.delivery_id] = "delivered"
        t4 = f"delivery-{fourth.delivery_id}"
        peer.history.extend(
            [
                *delivery_rows(t4, fourth.delivery_id),
                main_reply(t4, "should not project"),
                main_end(t4),
            ]
        )

        peer.corrupt = fault_kind
        await runner_for(main, path).run(until_idle())

        checkpoint = await main.checkpoint()
        assert checkpoint["block"] == "reconciliation_invalid"
        assert checkpoint["cursor"] == prior_cursor
        assert not rows(
            "SELECT reason FROM main_thread_terminals WHERE event_id=?", (fourth.id,)
        )

    run_peer(tmp_path, test, CorruptOverlapPeer)


def test_history_paging_detached_same_id_approval_shadow_fails_closed(tmp_path):
    """A detached approval_request shadow reusing the durable cursor id after
    a valid turn and budget event must fail closed instead of stopping paging
    and silently discarding the intervening turn and budget warning."""

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        for i in range(2):
            await main.enqueue(inbound(f"prior-{i}", stamp=i, channel="web"))
        await runner_for(main, path).run(until_idle())
        prior_cursor = (await main.checkpoint())["cursor"]
        prior_messages = len(rows("SELECT id FROM messages"))

        shadow_call = tool_use("c-shadow")["content"][0]["tool_call"]
        peer.history.extend(
            [
                warning_row("detached-shadow-70", budget_snapshot(3_600_000), 70),
                *main_wake("wake-between"),
                {
                    "id": prior_cursor,
                    "role": "system",
                    "event": "approval_request",
                    "request_id": "req-detached-shadow",
                    "tool_call": shadow_call,
                    "delegated": False,
                },
            ]
        )

        peer.calls.clear()
        await runner_for(main, path).run(until_idle())

        checkpoint = await main.checkpoint()
        assert checkpoint["block"] == "reconciliation_invalid"
        assert checkpoint["cursor"] == prior_cursor
        assert len(rows("SELECT id FROM messages")) == prior_messages

    run_peer(tmp_path, test, MainPeer)


def test_history_paging_completed_turns_rejects_detached_same_id_approval_shadow():
    """Direct replay over [real cursor, budget event, complete turn, detached
    same-id approval shadow] must fail closed rather than returning empty turns
    and the old cursor."""
    from nm_svc_agent import _main_replay

    prior_cursor = "end-t1"
    shadow_call = tool_use("c-shadow")["content"][0]["tool_call"]
    history = [
        *delivery_rows("t1", "d1"),
        main_reply("t1", "first"),
        main_end("t1"),
        warning_row("detached-shadow-70", budget_snapshot(3_600_000), 70),
        *delivery_rows("t2", "d2"),
        main_reply("t2", "second"),
        main_end("t2"),
        {
            "id": prior_cursor,
            "role": "system",
            "event": "approval_request",
            "request_id": "req-detached-shadow",
            "tool_call": shadow_call,
            "delegated": False,
        },
    ]
    with pytest.raises(main_thread.ThreadInvariant):
        _main_replay.completed_turns(history, prior_cursor, "d2", True)


def test_history_paging_detached_shadow_at_page_start_fails_closed_after_paging(
    tmp_path,
):
    """When a detached same-id approval shadow lands at index 0 of the newest
    page, paging continues to the preceding page and then rejects the detached
    shadow fail-closed rather than accepting or silently dropping prior rows."""

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        for i in range(2):
            await main.enqueue(inbound(f"prior-{i}", stamp=i, channel="web"))
        await runner_for(main, path).run(until_idle())
        prior_cursor = (await main.checkpoint())["cursor"]
        prior_messages = len(rows("SELECT id FROM messages"))

        shadow_call = tool_use("c-page0")["content"][0]["tool_call"]
        # 6 prior rows + 6 new rows (warning + 5-row wake) = 12; shadow lands at
        # index 12 (index 0 of newest 2-row page [12:14]).
        peer.history.extend(
            [
                warning_row("detached-page0-70", budget_snapshot(3_600_000), 70),
                *main_wake("wake-page0"),
                {
                    "id": prior_cursor,
                    "role": "system",
                    "event": "approval_request",
                    "request_id": "req-page0-detached",
                    "tool_call": shadow_call,
                    "delegated": False,
                },
                {"id": "trailing-note", "role": "system", "content": []},
            ]
        )
        assert len(peer.history) == 14
        assert peer.history[12]["id"] == prior_cursor

        peer.calls.clear()
        await runner_for(main, path).run(until_idle())

        cont_befores = [
            params["before"]
            for method, params in peer.calls
            if method == "session_history"
        ]
        # Must fetch preceding page [10:12] before proving index-12 shadow is detached.
        assert cont_befores == [12]
        checkpoint = await main.checkpoint()
        assert checkpoint["block"] == "reconciliation_invalid"
        assert checkpoint["cursor"] == prior_cursor
        assert len(rows("SELECT id FROM messages")) == prior_messages

    run_peer(tmp_path, test, MainPeer)


def test_history_paging_valid_adjacent_approval_lifecycle_group_across_pages(tmp_path):
    """An interrupted turn whose durable cursor points to an assistant anchor
    followed immediately by multiple adjacent same-id approval_request shadows
    is paged back across page boundaries to the anchor, validated as one atomic
    group, skips older pages, and projects the following budget event and turn."""

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        for i in range(2):
            await main.enqueue(inbound(f"old-{i}", stamp=i, channel="web"))
        await runner_for(main, path).run(until_idle())
        assert len(peer.history) == 6

        third = await main.enqueue(inbound("carrier-crash", stamp=2, channel="web"))
        await main.claim_next()
        await main.transition(third.id, "running")
        peer.delivered.add(third.delivery_id)
        peer.delivery_states[third.delivery_id] = "delivered"
        t3 = f"delivery-{third.delivery_id}"
        use_a = tool_use("c3a", "nm__nm_query", {"resource": "tickets.list"})
        use_b = tool_use("c3b", "nm__nm_query", {"resource": "pages.list"})
        carrier_id = f"carrier-{t3}"
        peer.history.extend(
            [
                *delivery_rows(t3, third.delivery_id),
                use_a,
                use_b,
                {
                    "id": carrier_id,
                    "role": "assistant",
                    "content": [use_a["content"][0], use_b["content"][0]],
                },
                {
                    "id": carrier_id,
                    "role": "system",
                    "event": "approval_request",
                    "request_id": "c3a",
                    "tool_call": use_a["content"][0]["tool_call"],
                    "delegated": False,
                },
                {
                    "id": carrier_id,
                    "role": "system",
                    "event": "approval_request",
                    "request_id": "c3b",
                    "tool_call": use_b["content"][0]["tool_call"],
                    "delegated": False,
                },
            ]
        )
        assert len(peer.history) == 12

        await runner_for(main, path).run(until_idle())
        assert (await main.checkpoint())["block"] is None
        assert (await main.checkpoint())["cursor"] == carrier_id

        # 1. Idle re-replay: newest page [10:12] holds only the two approval shadows;
        # paging continues one page to [8:10] to find the assistant anchor at index 9.
        peer.calls.clear()
        await runner_for(main, path).run(until_idle())
        cont_befores = [
            params["before"]
            for method, params in peer.calls
            if method == "session_history"
        ]
        assert cont_befores == [10]
        assert (await main.checkpoint())["block"] is None
        assert (await main.checkpoint())["cursor"] == carrier_id

        # 2. A budget warning and a complete turn arrive after the atomic group.
        fourth = await main.enqueue(inbound("after-group", stamp=3, channel="web"))
        await main.claim_next()
        await main.transition(fourth.id, "running")
        peer.delivered.add(fourth.delivery_id)
        peer.delivery_states[fourth.delivery_id] = "delivered"
        t4 = f"delivery-{fourth.delivery_id}"
        peer.history.extend(
            [
                warning_row("after-group-70", budget_snapshot(3_600_000), 70),
                *delivery_rows(t4, fourth.delivery_id),
                main_reply(t4, "projected after group"),
                main_end(t4),
            ]
        )
        assert len(peer.history) == 16

        peer.calls.clear()
        await runner_for(main, path).run(until_idle())
        cont_befores = [
            params["before"]
            for method, params in peer.calls
            if method == "session_history"
        ]
        # joined [14:16], then [12:14], [10:12] (shadows only), [8:10] (anchor at 9).
        # Older pages [6:8]..[0:2] are never requested.
        assert cont_befores == [14, 12, 10]
        assert (await main.checkpoint())["block"] is None
        assert (await main.checkpoint())["cursor"] == f"end-{t4}"
        assert rows(
            "SELECT reason FROM main_thread_terminals WHERE event_id=?", (fourth.id,)
        ) == [{"reason": "completed"}]
        replies = [
            r["text"]
            for r in rows(
                "SELECT text FROM messages WHERE role='assistant' AND state IS NULL ORDER BY rowid"
            )
        ]
        assert replies[-1] == "projected after group"

    run_peer(tmp_path, test, MainPeer)


@pytest.mark.parametrize(
    "case",
    [
        "detached_after_valid_group",
        "shadow_before_anchor_adjacent",
        "shadow_before_anchor_detached",
        "orphan_shadow_at_start",
        "orphan_shadow_middle",
        "non_assistant_anchor_with_shadow",
        "duplicate_non_approval_anchor",
        "duplicate_shadow_request_id",
        "empty_shadow_request_id",
        "missing_shadow_request_id",
        "non_string_shadow_request_id",
        "assistant_role_shadow",
    ],
)
def test_history_paging_cursor_group_rejects_malformed_approval_shapes(case):
    """Every detached, non-adjacent, preceding, orphan, non-assistant-anchored,
    duplicate, or malformed same-id approval shadow fails closed."""
    from nm_svc_agent import _main_replay

    use = tool_use("c1", "nm__nm_query", {"resource": "tickets.list"})
    call = use["content"][0]["tool_call"]
    cursor = "carrier-1"
    anchor = {"id": cursor, "role": "assistant", "content": [use["content"][0]]}
    next_turn = [
        *delivery_rows("t2", "d2"),
        main_reply("t2", "after"),
        main_end("t2"),
    ]

    def shadow(req_id="req-1", *, role="system"):
        row = {
            "id": cursor,
            "event": "approval_request",
            "request_id": req_id,
            "tool_call": call,
            "delegated": False,
        }
        if role is not None:
            row["role"] = role
        return row

    if case == "detached_after_valid_group":
        history = [anchor, shadow("req-1"), *next_turn, shadow("req-2")]
    elif case == "shadow_before_anchor_adjacent":
        history = [shadow("req-1"), anchor, *next_turn]
    elif case == "shadow_before_anchor_detached":
        history = [
            shadow("req-1"),
            {"id": "sep", "role": "system", "content": []},
            anchor,
            *next_turn,
        ]
    elif case == "orphan_shadow_at_start":
        history = [shadow("req-1"), *next_turn]
    elif case == "orphan_shadow_middle":
        history = [
            {"id": "sep", "role": "system", "content": []},
            shadow("req-1"),
            *next_turn,
        ]
    elif case == "non_assistant_anchor_with_shadow":
        history = [main_end("t1") | {"id": cursor}, shadow("req-1"), *next_turn]
    elif case == "duplicate_non_approval_anchor":
        history = [anchor, *next_turn, {"id": cursor, "role": "system", "content": []}]
    elif case == "duplicate_shadow_request_id":
        history = [anchor, shadow("req-1"), shadow("req-1"), *next_turn]
    elif case == "empty_shadow_request_id":
        history = [anchor, shadow(""), *next_turn]
    elif case == "missing_shadow_request_id":
        bad = shadow("req-1")
        del bad["request_id"]
        history = [anchor, bad, *next_turn]
    elif case == "non_string_shadow_request_id":
        history = [anchor, shadow(123), *next_turn]
    elif case == "assistant_role_shadow":
        history = [anchor, shadow("req-1", role="assistant"), *next_turn]
    else:
        raise AssertionError(case)

    with pytest.raises(main_thread.ThreadInvariant):
        _main_replay.completed_turns(history, cursor, "d2", True)


def test_history_paging_orphan_cursor_shadow_at_session_start_blocks(tmp_path):
    """An orphan same-id approval shadow at index 0 of the entire session (no
    non-approval anchor anywhere back to next_before=None) must fail closed."""

    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        await main.enqueue(inbound("seed", stamp=0, channel="web"))
        await runner_for(main, path).run(until_idle())
        prior_cursor = (await main.checkpoint())["cursor"]

        shadow_call = tool_use("c-orphan")["content"][0]["tool_call"]
        # Replace history with an orphan shadow at index 0 + a new wake turn.
        peer.history[:] = [
            {
                "id": prior_cursor,
                "role": "system",
                "event": "approval_request",
                "request_id": "req-orphan",
                "tool_call": shadow_call,
                "delegated": False,
            },
            *main_wake("wake-orphan"),
        ]

        await runner_for(main, path).run(until_idle())
        checkpoint = await main.checkpoint()
        assert checkpoint["block"] == "reconciliation_invalid"
        assert checkpoint["cursor"] == prior_cursor

    run_peer(tmp_path, test, MainPeer)
