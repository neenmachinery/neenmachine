"""Resident provider sync and usage recovery over the pinned socket interface."""

import asyncio

import pytest
from nm_core.agent import ABORT_EXPECTED
from nm_svc_agent.main_thread import MainThread
from test_native_agent_main_api import mounted
from test_native_agent_main_runner import (
    MainPeer,
    StopPeer,
    ended_turn,
    open_root,
    run_peer,
    runner_for,
    until_idle,
    within,
)
from test_native_agent_main_thread import inbound, rows


class AccountPeer(MainPeer):
    def __init__(self):
        super().__init__()
        self.model = "gpt-5.6-luna"
        self.login = True
        self.account = "codex:default"
        self.limits = []
        self.limited_frames = []
        self.busy_at_switch = None

    def apply(self, method, params):
        if method == "hello" and "notification_context_v1" not in params["features"]:
            # The home-only controller can negotiate and list accounts, but
            # has no session authority for a switch.
            return super().apply(
                method,
                {
                    **params,
                    "features": [*params["features"], "notification_context_v1"],
                },
            )
        if method == "session_settings":
            return {
                "result": {"model": self.model, "approval_mode": self.approval_mode}
            }
        if method == "model_catalog":
            providers = {
                "gpt-5.6-luna": "codex",
                "claude-sonnet-4-6": "claude",
                "claude-opus-5": "claude",
            }
            return {"result": {"models": list(providers), "providers": providers}}
        if method == "set_settings":
            assert not self.running_turn and set(params) == {
                "session_id",
                "model",
                "approval_mode",
            }
            if not self.login:
                return {"error": {"code": -32000, "message": "Log in first"}}
            self.model, self.approval_mode = params["model"], params["approval_mode"]
            return {
                "result": {"model": self.model, "approval_mode": self.approval_mode}
            }
        if method == "account_switch":
            if self.running_turn:
                self.busy_at_switch = True
                return {"error": {"code": -32004}}
            hello_index = max(
                i for i, (name, _) in enumerate(self.calls) if name == "hello"
            )
            if not any(
                name in ("resume", "new_session")
                for name, _ in self.calls[hello_index:]
            ):
                return {"error": {"code": -32003}}
            self.account = params["account"]
            return {"result": {"account": self.account, "replay": False}}
        if method == "account_list":
            return {"result": {"revision": "0" * 64, "data": {"accounts": []}}}
        result = super().apply(method, params)
        if method == "send" and self.limits:
            alternative = self.limits.pop(0)
            turn = self.history[-1]["data"]["turn_id"]
            self.history[-1]["data"]["reason"] = "error"
            # Model text from the failed attempt must not become a reply.
            self.history[-2]["content"][0]["text"] = "failed attempt text"
            self.limited_frames = [
                ("turn_start", {"turn_id": turn, "cause": None}),
                (
                    "account_limit",
                    {
                        "account": self.account,
                        "alternative": alternative,
                        "action": "switch" if alternative else "accounts",
                        "reset_local": "dec 22 09:30 pst",
                    },
                ),
                ("error", {}),
            ]
        return result

    async def write(self, writer, frame):
        await super().write(writer, frame)
        if self.limited_frames:
            batch, self.limited_frames = self.limited_frames, []
            for seq, (event, data) in enumerate(batch, 1):
                await super().write(
                    writer,
                    {
                        "jsonrpc": "2.0",
                        "method": "event",
                        "params": {
                            "event": event,
                            "data": data,
                            "seq": seq,
                            "session_id": "root",
                            "stream_id": f"stream-{self.streams}",
                        },
                    },
                )


@pytest.mark.parametrize(
    ("model", "login"), [(None, True), ("claude-opus-5", True), (None, False)]
)
def test_provider_sync_on_resume(tmp_path, monkeypatch, model, login):
    async def check(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        assert (await main.enqueue(inbound("sync"))).state == "accepted"
        monkeypatch.setenv("NM_AGENT_PROVIDER", "claude")
        if model:
            monkeypatch.setenv("NM_AGENT_MODEL", model)
        peer.login = login
        await runner_for(main, path).run(until_idle())
        calls = [method for method, _ in peer.calls]
        if login:
            assert peer.model == (model or "claude-sonnet-4-6")
            assert (
                calls.index("resume")
                < calls.index("set_settings")
                < calls.index("send")
            )
        else:
            assert (await main.checkpoint())["block"] == "provider_login_required"
            assert not peer.sends
        assert (await main.checkpoint())["session_id"] == "root"

    run_peer(tmp_path, check, AccountPeer)


@pytest.mark.parametrize(
    ("limits", "notice"),
    [
        (["codex:other"], False),
        ([None], True),
        (["codex:other", "codex:third"], True),
    ],
)
def test_usage_limit_recovers_with_one_origin_reply(tmp_path, limits, notice):
    async def check(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        first = await main.enqueue(inbound("first", channel="imessage"))
        second = await main.enqueue(inbound("second", stamp=1))
        peer.limits = limits.copy()
        await runner_for(main, path).run(until_idle())
        switches = [p for method, p in peer.calls if method == "account_switch"]
        retry = limits[0] is not None
        assert switches == (
            [{"session_id": "root", "account": "codex:other"}] if retry else []
        )
        assert len(peer.sends) == 2 + retry
        assert (
            peer.sends[0] == first.delivery_id and peer.sends[-1] == second.delivery_id
        )
        assert len(set(peer.sends)) == len(peer.sends)
        assert peer.busy_at_switch is None
        out = await main.next_outbound("imessage")
        assert out.event_id == first.id
        assert out.payload == (
            "out of usage until dec 22 09:30 pst" if notice else "input first"
        )
        await main.ack_outbound("imessage", out.id)
        await runner_for(main, path).run(until_idle())
        assert await main.next_outbound("imessage") is None
        assert [
            r["text"]
            for r in rows(
                "SELECT text FROM messages WHERE role='assistant' ORDER BY rowid"
            )
        ] == (["input second"] if notice else ["input first", "input second"])

    run_peer(tmp_path, check, AccountPeer)


def test_web_switch_uses_resident_controller(tmp_path):
    async def check(peer, path):
        _main, service, http, _ = await mounted(path)
        peer.operations["fixture"] = {}
        stop = asyncio.Event()
        task = asyncio.create_task(service.runner.run(stop))
        try:
            await within(service.runner.attached.wait())
            async with http:
                response = await http.post(
                    "/agent/api/accounts/switch",
                    json={
                        "account": "codex:other",
                        "confirm": True,
                    },
                )
            assert response.status_code == 200, response.text
            assert response.json()["replay"] is False
            assert peer.account == "codex:other"
        finally:
            stop.set()
            await within(task)

    run_peer(tmp_path, check, AccountPeer)


def test_usage_retry_survives_lost_send_ack(tmp_path):
    async def check(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        first = await main.enqueue(inbound("first", channel="imessage"))
        peer.limits = ["codex:other"]
        runner = runner_for(main, path)
        await runner.run(until_idle())
        assert len(peer.sends) == 2
        assert (await main.active()).delivery_id == peer.sends[-1]
        assert await main.next_outbound("imessage") is None
        await runner_for(main, path).run(until_idle())
        assert len(peer.sends) == 2  # delivery_status proves the retry was accepted
        assert [p["account"] for m, p in peer.calls if m == "account_switch"] == [
            "codex:other"
        ]
        out = await main.next_outbound("imessage")
        assert (out.event_id, out.payload) == (first.id, "input first")
        await main.ack_outbound("imessage", out.id)
        assert await main.next_outbound("imessage") is None

    class LostAckPeer(AccountPeer):
        def apply(self, method, params):
            if method == "account_switch":
                self.fault = ("send", "after")
            return super().apply(method, params)

    run_peer(tmp_path, check, LostAckPeer)


class HoldPeer(StopPeer, AccountPeer):
    """zeta c54509e: a subscription limit holds the turn until its reset.

    The first send holds; a later send (the retry) completes at once.
    """

    def apply(self, method, params):
        if method == "send" and self.sends:
            return MainPeer.apply(self, method, params)
        return super().apply(method, params)


@pytest.mark.parametrize("negotiated", [False, True], ids=["pin", "conditional"])
@pytest.mark.parametrize("alternative", [None, "anthropic:other"])
def test_held_usage_limit_is_aborted_then_recovered(tmp_path, negotiated, alternative):
    """A held turn never blocks the queue: abort it, then retry or notify once."""

    async def check(peer, path):
        if negotiated:
            peer.optional = [ABORT_EXPECTED]
        peer.account = "anthropic:default"
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("held", channel="imessage"))
        turn = f"delivery-{item.delivery_id}"
        peer.on_abort = lambda: peer.history.extend(ended_turn(turn, "user_stop"))
        runner = runner_for(await MainThread.open(), path)
        task = asyncio.create_task(runner.run(until_idle()))
        try:
            await within(peer.sent.wait())
            await peer.push("user_message", delivery_id=item.delivery_id, mode="send")
            await peer.push(
                "turn_start", data={"turn": 1, "cause": None, "turn_id": turn}
            )
            await peer.push(
                "account_limit",
                data={
                    "account": "anthropic:default",
                    "alternative": alternative,
                    "action": "switch" if alternative else "accounts",
                    "reset_local": "dec 21 01:00 est",
                },
            )
            await within(task)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert [m for m, _ in peer.calls].count("abort") == 1
        switches = [p["account"] for m, p in peer.calls if m == "account_switch"]
        assert switches == ([alternative] if alternative else [])
        assert len(peer.sends) == 1 + bool(alternative)
        out = await main.next_outbound("imessage")
        assert out.event_id == item.id
        assert out.payload == (
            "input held" if alternative else "out of usage until dec 21 01:00 est"
        )
        await main.ack_outbound("imessage", out.id)
        assert await main.next_outbound("imessage") is None
        assert (await main.checkpoint())["block"] is None

    run_peer(tmp_path, check, HoldPeer)
