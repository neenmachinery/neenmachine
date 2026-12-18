"""Resident provider sync and usage recovery over the pinned socket interface."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from nm_core.agent import ABORT_EXPECTED
from nm_svc_agent import zeta_client
from nm_svc_agent.main_thread import MainThread
from test_native_agent_main_api import mounted
from test_native_agent_main_runner import (
    MainPeer,
    StopPeer,
    aborts,
    ended_turn,
    main_wake,
    open_root,
    outbound,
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
        self.limit_text = None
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
            # A rejected request writes no text; `limit_text` is a reply from
            # an earlier request of the same turn.
            if self.limit_text:
                self.history[-2]["content"][0]["text"] = self.limit_text
            else:
                del self.history[-2]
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


@pytest.mark.parametrize("alternative", [None, "codex:other"])
@pytest.mark.parametrize("channel", ["imessage", "web"])
def test_usage_limit_after_a_reply_keeps_that_reply(tmp_path, alternative, channel):
    """A limit in a later request of a turn: its text is the one reply."""

    async def check(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("first", channel=channel))
        peer.limits = [alternative]
        peer.limit_text = "earlier answer"
        await runner_for(main, path).run(until_idle())
        assert peer.sends == [item.delivery_id], "no retry after a reply"
        assert not [m for m, _ in peer.calls if m == "account_switch"]
        assert [
            r["text"] for r in rows("SELECT text FROM messages WHERE role='assistant'")
        ] == ["earlier answer"]
        assert outbound() == (
            [{"event_id": item.id, "channel": channel, "payload": "earlier answer"}]
            if channel == "imessage"
            else []
        )
        assert (await main.ended(item.id))["reason"] == "account_limit"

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

    The first send holds; a later send (the retry) completes at once unless
    `hold_all` is set. `joined` is set by each history join after a send.
    """

    def __init__(self):
        super().__init__()
        self.hold_all = False
        self.joined = asyncio.Event()

    def apply(self, method, params):
        if method == "send":
            self.joined.clear()
        if method == "session_history_and_subscribe":
            self.joined.set()
        if method == "send" and self.sends and not self.hold_all:
            return MainPeer.apply(self, method, params)
        return super().apply(method, params)


@pytest.mark.parametrize("negotiated", [False, True], ids=["pin", "conditional"])
@pytest.mark.parametrize(
    ("alternative", "retry_held"),
    [(None, False), ("anthropic:other", False), ("anthropic:other", True)],
    ids=["notice", "retry", "retry-held"],
)
def test_held_usage_limit_is_aborted_then_recovered(
    tmp_path, negotiated, alternative, retry_held
):
    """A held turn never blocks the queue: abort it, then retry or notify once."""

    async def check(peer, path):
        if negotiated:
            peer.optional = [ABORT_EXPECTED]
        peer.account = "anthropic:default"
        peer.hold_all = retry_held
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("held", channel="imessage"))
        peer.on_abort = lambda: peer.history.extend(
            ended_turn(f"delivery-{peer.sends[-1]}", "user_stop")
        )
        limits = [
            ("anthropic:default", alternative, "dec 21 01:00 est"),
            ("anthropic:other", "anthropic:default", "dec 22 02:00 est"),
        ]
        runner = runner_for(await MainThread.open(), path)
        task = asyncio.create_task(runner.run(until_idle()))
        try:
            for attempt in range(1 + retry_held):
                while len(peer.sends) <= attempt:
                    await within(peer.sent.wait())
                    peer.sent.clear()
                await within(peer.joined.wait())
                delivery = peer.sends[-1]
                account, other, reset = limits[attempt]
                await peer.push("user_message", delivery_id=delivery, mode="send")
                await peer.push(
                    "turn_start",
                    data={
                        "turn": attempt + 1,
                        "cause": None,
                        "turn_id": f"delivery-{delivery}",
                    },
                )
                await peer.push(
                    "account_limit",
                    data={
                        "account": account,
                        "alternative": other,
                        "action": "switch" if other else "accounts",
                        "reset_local": reset,
                    },
                )
            await within(task)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert [m for m, _ in peer.calls].count("abort") == 1 + retry_held
        switches = [p["account"] for m, p in peer.calls if m == "account_switch"]
        assert switches == ([alternative] if alternative else [])
        assert len(peer.sends) == 1 + bool(alternative)
        out = await main.next_outbound("imessage")
        assert out.event_id == item.id
        assert out.payload == (
            "input held"
            if alternative and not retry_held
            else f"out of usage until {limits[retry_held][2]}"
        )
        await main.ack_outbound("imessage", out.id)
        assert await main.next_outbound("imessage") is None
        assert (await main.checkpoint())["block"] is None

    run_peer(tmp_path, check, HoldPeer)


@pytest.mark.parametrize("negotiated", [False, True], ids=["pin", "conditional"])
def test_held_wake_turn_is_stopped_and_the_queue_moves_on(tmp_path, negotiated):
    """A held notification turn has no owner: stop it once, post no reply."""

    class WakeHoldPeer(HoldPeer):
        def apply(self, method, params):
            if method == "send":
                return MainPeer.apply(self, method, params)
            return super().apply(method, params)

    async def check(peer, path):
        if negotiated:
            peer.optional = [ABORT_EXPECTED]
        main = await MainThread.open()
        await open_root(peer, path, main)
        peer.joined.clear()
        peer.history.extend(main_wake("wake")[:-2])  # open: no reply, no end
        peer.running_turn = True
        peer.on_abort = lambda: peer.history.extend(ended_turn("wake", "user_stop"))
        item = await main.enqueue(inbound("next", channel="imessage"))
        task = asyncio.create_task(
            runner_for(await MainThread.open(), path).run(until_idle())
        )
        try:
            await within(peer.joined.wait())
            await peer.push(
                "turn_start",
                data={"turn": 1, "cause": [{"kind": "task_exited"}], "turn_id": "wake"},
            )
            await peer.push(
                "account_limit",
                data={
                    "account": "codex:default",
                    "alternative": "codex:other",
                    "action": "switch",
                    "reset_local": "dec 21 01:00 est",
                },
            )
            await asyncio.wait({task}, timeout=5)
            assert aborts(peer) == [{"scope": "foreground"}], (
                "a held wake turn must be stopped once, unconditionally"
            )
            await within(task)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert not [m for m, _ in peer.calls if m == "account_switch"]
        assert peer.sends == [item.delivery_id]
        assert outbound() == [
            {"event_id": item.id, "channel": "imessage", "payload": "input next"}
        ]
        assert (await main.checkpoint())["block"] is None

    run_peer(tmp_path, check, WakeHoldPeer)


class Clock(datetime):
    """zeta_client's clock in these tests: a fixed time the peer moves."""

    at = datetime(2026, 12, 21, 6, 0, 0, 123456, UTC)

    @classmethod
    def now(cls, tz=None):
        return cls.at


def stamp(moment):
    return moment.isoformat().replace("+00:00", "Z")


class RescheduledWakePeer(HoldPeer):
    """zeta c54509e: an aborted notification turn is rescheduled (control.py
    _schedule_background_wake). The retry starts with a new turn id, makes a
    new provider request on the limited account, and holds again. zeta
    classifies each attempt again: `limit(attempt)` names its account and
    resets_at. `after_abort(attempt)` runs before the retry, to move the clock.
    """

    CAP = 6  # attempts the fake allows, so a looping runner still ends

    def __init__(self):
        super().__init__()
        self.limit = lambda attempt: ("codex:default", "2026-12-22T06:00:00Z")
        self.after_abort = lambda attempt: None
        self.attempts = 0
        self.on_abort = lambda: self.history.extend(
            ended_turn(f"wake{self.attempts}", "user_stop")
        )

    def apply(self, method, params):
        if method == "send":
            return MainPeer.apply(self, method, params)
        return super().apply(method, params)

    def open_wake(self):
        self.attempts += 1
        self.history.extend(main_wake(f"wake{self.attempts}")[:-2])  # no end
        self.running_turn = True

    async def push_held(self):
        turn = f"wake{self.attempts}"
        account, resets_at = self.limit(self.attempts)
        await self.push(
            "turn_start",
            data={"turn": 1, "cause": [{"kind": "task_exited"}], "turn_id": turn},
        )
        await self.push(
            "account_limit",
            data={
                "account": account,
                "resets_at": resets_at,
                "window_minutes": 300,
                "reset_local": "dec 21 01:00 est",
                "action": "switch",
                "alternative": "codex:other",
            },
        )

    async def end_aborted(self, event="turn_aborted"):
        await super().end_aborted(event)
        if self.attempts < self.CAP:
            self.after_abort(self.attempts)
            self.open_wake()
            await self.push_held()


def moving_reset(delay):
    """zeta's reset from the current time: Anthropic's long 429 uses
    now + retry_after, an extra-usage 400 without a reset header now + 300 s.
    The clock moves between attempts, so each resets_at has new microseconds.
    """

    def limit(attempt):
        Clock.at += timedelta(microseconds=7919 * attempt)
        return "anthropic:default", stamp(Clock.at + timedelta(seconds=delay))

    return limit


def reset_passes(attempt):
    if attempt == 1:  # the first stored reset passes before the retry
        Clock.at += timedelta(hours=2)


EPISODES = {
    # name: (limit, after_abort, expected aborts)
    "stable": (lambda attempt: ("codex:default", "2026-12-21T07:00:00Z"), None, 1),
    "extra_usage": (moving_reset(300), None, 1),
    "retry_after": (moving_reset(1800), None, 1),
    "reset_passed": (
        lambda attempt: ("codex:default", stamp(Clock.at + timedelta(hours=1))),
        reset_passes,
        2,
    ),
    "other_account": (
        lambda attempt: (
            "codex:default" if attempt == 1 else "codex:other",
            "2026-12-21T07:00:00Z",
        ),
        None,
        2,
    ),
}


@pytest.mark.parametrize("negotiated", [False, True], ids=["pin", "conditional"])
@pytest.mark.parametrize("episode", list(EPISODES))
def test_held_wake_is_stopped_once_per_limit_episode(
    tmp_path, monkeypatch, negotiated, episode
):
    """A rescheduled wake that holds on the same account is not stopped again.

    It holds until the reset stored at the abort, even when zeta builds each
    attempt's reset from the current time; the queue waits for it instead of
    looping abort and provider retry. A passed reset or another account is a
    new episode.
    """
    limit, after_abort, expected = EPISODES[episode]
    monkeypatch.setattr(zeta_client, "datetime", Clock)
    monkeypatch.setattr(Clock, "at", Clock.at)

    async def check(peer, path):
        if negotiated:
            peer.optional = [ABORT_EXPECTED]
        peer.limit = limit
        if after_abort:
            peer.after_abort = after_abort
        main = await MainThread.open()
        await open_root(peer, path, main)
        peer.joined.clear()
        peer.open_wake()
        item = await main.enqueue(inbound("next", channel="imessage"))
        task = asyncio.create_task(
            runner_for(await MainThread.open(), path).run(until_idle())
        )
        try:
            await within(peer.joined.wait())
            await peer.push_held()
            # A looping runner aborts each held retry at once; give it time.
            await asyncio.wait({task}, timeout=1)
            assert len(aborts(peer)) == expected, "one abort per limit episode"
            assert peer.attempts == expected + 1, "bounded provider attempts"
            assert not peer.sends, "the queue waits for the held wake"
            # The reset: the held wake finishes and the queue moves on.
            peer.history.extend(ended_turn(f"wake{peer.attempts}", "completed"))
            peer.running_turn = False
            await peer.push("agent_end")
            await within(task)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert peer.sends == [item.delivery_id]
        assert outbound() == [
            {"event_id": item.id, "channel": "imessage", "payload": "input next"}
        ]

    run_peer(tmp_path, check, RescheduledWakePeer)


@pytest.mark.parametrize("requester", ["web", "imessage"])
def test_requested_stop_of_a_held_turn_wins_over_the_limit(tmp_path, requester):
    """A stop asked during a hold ends the event with one text, not two."""

    async def check(peer, path):
        peer.account = "anthropic:default"
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("held", channel="imessage"))
        turn = f"delivery-{item.delivery_id}"
        aborted = asyncio.Event()

        def on_abort():
            peer.history.extend(ended_turn(turn, "user_stop"))
            aborted.set()

        peer.on_abort = on_abort
        peer.abort_end = asyncio.Event()
        task = asyncio.create_task(
            runner_for(await MainThread.open(), path).run(until_idle())
        )
        try:
            await within(peer.sent.wait())
            await within(peer.joined.wait())
            await peer.push("user_message", delivery_id=item.delivery_id, mode="send")
            await peer.push(
                "turn_start", data={"turn": 1, "cause": None, "turn_id": turn}
            )
            await peer.push(
                "account_limit",
                data={
                    "account": "anthropic:default",
                    "alternative": "anthropic:other",
                    "action": "switch",
                    "reset_local": "dec 21 01:00 est",
                },
            )
            await within(aborted.wait())
            # The stop arrives while the held turn is ending.
            assert await main.cancel(
                item.id, channel=requester, external_thread="owner", expect="running"
            )
            peer.abort_end.set()
            await within(task)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert len(peer.sends) == 1
        assert not [m for m, _ in peer.calls if m == "account_switch"]
        # iMessage confirms its own stop when asked; a web stop texts one notice.
        assert [r["payload"] for r in outbound()] == (
            ["stopped from web"] if requester == "web" else []
        )
        assert (await main.ended(item.id))["requested_by"] == requester

    run_peer(tmp_path, check, HoldPeer)
