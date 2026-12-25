"""Resident provider sync and usage recovery over the pinned socket interface."""

import asyncio
import time
from contextlib import closing

import pytest
from nm_core.agent import ABORT_EXPECTED
from nm_core.db import connect
from nm_svc_agent.main_thread import MainThread
from test_native_agent_main_api import mounted
from test_native_agent_main_runner import (
    MainPeer,
    StopPeer,
    aborts,
    delivery_rows,
    ended_turn,
    main_wake,
    open_root,
    run_peer,
    runner_for,
    until_idle,
    within,
)
from test_native_agent_main_thread import inbound, rows


def outbound():
    """Every texted row: the host's rows and the message() rows, in order."""
    return rows(
        """SELECT event_id,channel,payload FROM (
            SELECT event_id,channel,payload,created_at AS at,seq
            FROM main_thread_outbound
            UNION ALL
            SELECT event_id,'imessage',text,created_at,seq FROM main_thread_messages
        ) ORDER BY at,seq"""
    )


def owner(out):
    """The event an outbox row answers (a message() row records its turn's)."""
    if out.event_id:
        return out.event_id
    return rows("SELECT event_id FROM main_thread_messages WHERE id=?", (out.id,))[0][
        "event_id"
    ]


class AccountPeer(MainPeer):
    def __init__(self):
        super().__init__()
        self.model = "gpt-5.6-luna"
        self.login = True
        self.account = "codex:default"
        self.limits = []
        self.limit_text = None
        self.limit_fields = {"reset_known": True}
        self.limited_frames = []
        self.busy_at_switch = None

    def apply(self, method, params):
        if method == "session_settings":
            return {
                "result": {
                    "model": self.model,
                    "approval_mode": self.approval_mode,
                    "relay_assignment_senders": self.relay_senders,
                }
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
            # The text turn's message() call (MainPeer `texted`) is that text.
            with closing(connect("agent")) as db:
                event = params["host_context"]["data"]["event_id"]
                if self.limit_text:
                    db.execute(
                        "UPDATE main_thread_messages SET text=? WHERE event_id=?",
                        (self.limit_text, event),
                    )
                else:
                    db.execute(
                        "DELETE FROM main_thread_messages WHERE event_id=?", (event,)
                    )
                db.commit()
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
                        **self.limit_fields,
                    },
                ),
                ("error", {}),
            ]
        return result

    async def write(self, writer, frame):
        await super().write(writer, frame)
        if self.limited_frames:
            batch, self.limited_frames = self.limited_frames, []
            for seq, (event, data, *extra) in enumerate(batch, 1):
                await super().write(
                    writer,
                    {
                        "jsonrpc": "2.0",
                        "method": "event",
                        "params": {
                            "event": event,
                            **(extra[0] if extra else {}),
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
        await main.enqueue(inbound("sync"))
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
        assert owner(out) == first.id
        assert out.payload == (
            "out of usage until dec 22 09:30 pst" if notice else "input first"
        )
        await main.ack_outbound("imessage", out.id)
        await runner_for(main, path).run(until_idle())
        assert await main.next_outbound("imessage") is None
        assert [
            r["text"]
            for r in rows(
                "SELECT text FROM messages WHERE role='assistant' AND state IS NULL ORDER BY rowid"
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
            r["text"]
            for r in rows(
                "SELECT text FROM messages WHERE role='assistant' AND state IS NULL"
            )
        ] == ["earlier answer"]
        assert outbound() == (
            [{"event_id": item.id, "channel": channel, "payload": "earlier answer"}]
            if channel == "imessage"
            else []
        )
        assert (await main.ended(item.id))["reason"] == "account_limit"

    run_peer(tmp_path, check, AccountPeer)


@pytest.mark.parametrize(
    ("fields", "notice"),
    [
        (
            {"reset_known": True, "detail": "ignored with a known reset"},
            "out of usage until dec 22 09:30 pst",
        ),
        ({"reset_known": False}, "out of usage; the provider gave no reset time"),
        (
            {
                "reset_known": False,
                "detail": "You're out of extra usage. Add more at "
                "claude.ai/settings/usage?token=abc123 and keep going.",
            },
            (
                "out of usage; the provider gave no reset time (You're out of extra "
                "usage. Add more at claude.ai/settings/usage?token=[redacted] and "
                "keep going.)"
            ),
        ),
        (
            {"reset_known": False, "detail": "x" * 301},
            "out of usage; the provider gave no reset time",
        ),
        (
            {"reset_known": False, "detail": "two\nlines"},
            "out of usage; the provider gave no reset time",
        ),
        ({}, "out of usage; the provider gave no reset time"),
    ],
    ids=["known", "unknown", "detail", "long-detail", "multiline-detail", "absent"],
)
def test_usage_limit_notice_names_a_reset_only_when_known(tmp_path, fields, notice):
    """zeta 0642b1e (ZETA-537): without a known reset, `reset_local` is only
    zeta's next check time; the notice must not present it as a reset."""

    async def check(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("first", channel="imessage"))
        peer.limits = [None]
        peer.limit_fields = fields
        await runner_for(main, path).run(until_idle())
        assert outbound() == [
            {"event_id": item.id, "channel": "imessage", "payload": notice}
        ]
        assert (await main.ended(item.id))["reason"] == "account_limit"

    run_peer(tmp_path, check, AccountPeer)


class BudgetPeer(AccountPeer):
    """A send that zeta refuses with `session_tree_budget_exhausted`: the root
    still has an old budget the runner could not clear."""

    def __init__(self):
        super().__init__()
        self.budget_data = {}

    def apply(self, method, params):
        result = super().apply(method, params)
        if method == "send" and self.limited_frames:
            start = self.limited_frames[0]
            error = {
                "code": "session_tree_budget_exhausted",
                "message": "session tree usage budget exhausted",
            }
            self.limited_frames = [start, ("error", self.budget_data, {"error": error})]
        return result


@pytest.mark.parametrize(
    ("data", "notice"),
    [
        (
            {"session_tree_budget_window": {"ends_at": "2026-12-25T00:00:00+00:00"}},
            "out of usage until dec 25 00:00 utc (this conversation's old daily budget)",
        ),
        ({}, "out of usage (this conversation's old usage budget)"),
    ],
    ids=["window", "no-window"],
)
@pytest.mark.parametrize("channel", ["imessage", "web"])
def test_budget_refusal_uses_the_usage_notice(
    tmp_path, monkeypatch, channel, data, notice
):
    """A failed budget clear: the later refusal reads as a usage limit, not
    a plain error."""
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()

    async def check(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("first", channel=channel))
        peer.limits = [None]
        peer.budget_data = data
        await runner_for(main, path).run(until_idle())
        assert peer.sends == [item.delivery_id], "no account to retry on"
        assert outbound() == (
            [{"event_id": item.id, "channel": "imessage", "payload": notice}]
            if channel == "imessage"
            else []
        )
        assert [
            r["text"]
            for r in rows(
                "SELECT text FROM messages WHERE role='assistant' AND state IS NULL"
            )
        ] == ([] if channel == "imessage" else [notice])
        assert (await main.ended(item.id))["reason"] == "account_limit"

    try:
        run_peer(tmp_path, check, BudgetPeer)
    finally:
        monkeypatch.undo()
        time.tzset()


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
        await runner_for(main, path).run(until_idle())
        assert len(peer.sends) == 2  # delivery_status proves the retry was accepted
        assert [p["account"] for m, p in peer.calls if m == "account_switch"] == [
            "codex:other"
        ]
        out = await main.next_outbound("imessage")
        assert (owner(out), out.payload) == (first.id, "input first")
        await main.ack_outbound("imessage", out.id)
        assert await main.next_outbound("imessage") is None

    class LostAckPeer(AccountPeer):
        def apply(self, method, params):
            if method == "account_switch":
                self.fault = ("send", "after")
            return super().apply(method, params)

    run_peer(tmp_path, check, LostAckPeer)


class HoldPeer(StopPeer, AccountPeer):
    """zeta: a subscription limit holds a delivery's turn until its reset.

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
            self.texts = True  # the retry completes at once
            return MainPeer.apply(self, method, params)
        return super().apply(method, params)


def held_record(delivery, account):
    """zeta 0642b1e (ZETA-539): a stopped hold keeps one failed assistant row
    per hold episode before its user_stop turn end (the `failed_turn` shape in
    serve-protocol `session_history`). It has no content: it is no reply."""
    return {
        "id": f"held-{delivery}",
        "role": "assistant",
        "content": [],
        "tool_result": None,
        "failed_turn": {
            "code": "subscription_limit",
            "message": f"{account} · 2 held attempts, 2026-12-21 01:00–01:05 UTC, "
            "stopped during the hold · You're out of extra usage. (req_011Test)",
            "provider_error": True,
        },
    }


@pytest.mark.parametrize("record", [False, True], ids=["bare", "held-record"])
@pytest.mark.parametrize("negotiated", [False, True], ids=["pin", "conditional"])
@pytest.mark.parametrize(
    ("alternative", "retry_held"),
    [(None, False), ("anthropic:other", False), ("anthropic:other", True)],
    ids=["notice", "retry", "retry-held"],
)
def test_held_usage_limit_is_aborted_then_recovered(
    tmp_path, negotiated, alternative, retry_held, record
):
    """A held turn never blocks the queue: abort it, then retry or notify once.

    With the held-attempt record the outcome is the same: one text, and the
    record is neither a reply nor a second notice."""

    async def check(peer, path):
        if negotiated:
            peer.optional = [ABORT_EXPECTED]
        peer.account = "anthropic:default"
        peer.hold_all = retry_held
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("held", channel="imessage"))
        limits = [
            ("anthropic:default", alternative, "dec 21 01:00 est"),
            ("anthropic:other", "anthropic:default", "dec 22 02:00 est"),
        ]
        peer.on_abort = lambda: peer.history.extend(
            [
                *([held_record(peer.sends[-1], peer.account)] if record else []),
                *ended_turn(f"delivery-{peer.sends[-1]}", "user_stop"),
            ]
        )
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
                        "reset_known": True,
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
        assert owner(out) == item.id
        assert out.payload == (
            "input held"
            if alternative and not retry_held
            else f"out of usage until {limits[retry_held][2]}"
        )
        await main.ack_outbound("imessage", out.id)
        assert await main.next_outbound("imessage") is None
        assert (await main.checkpoint())["block"] is None
        assert [
            r["text"]
            for r in rows(
                "SELECT text FROM messages WHERE role='assistant' AND state IS NULL"
            )
        ] == ([out.payload] if alternative and not retry_held else []), (
            "the held record is not a reply"
        )

    run_peer(tmp_path, check, HoldPeer)


class LimitedWakePeer(HoldPeer):
    """zeta cca40da (ZETA-534): a notification turn on a limited account does
    not hold. It ends at once with account_limit and error subscription_limit,
    and its notifications stay pending until the reset."""

    def __init__(self):
        super().__init__()
        self.read_all = asyncio.Event()  # a replay read the whole history
        self.texts = True  # its sends complete at once

    def apply(self, method, params):
        if method == "send":
            return MainPeer.apply(self, method, params)
        result = super().apply(method, params)
        if method.startswith("session_history") and not result["result"].get(
            "next_before"
        ):
            self.read_all.set()
        return result

    async def limited_wake(self, turn):
        """The live frames of a limited wake; the history already holds its end."""
        await self.push(
            "turn_start",
            data={"turn": 1, "cause": [{"kind": "task_exited"}], "turn_id": turn},
        )
        await self.push(
            "account_limit",
            data={
                "account": "codex:default",
                "alternative": "codex:other",
                "action": "switch",
                "reset_local": "dec 21 01:00 est",
                "reset_known": True,
            },
        )
        # The runner reads account_limit before the error arrives.
        await asyncio.sleep(0.1)
        assert aborts(self) == [], "zeta ends a limited wake by itself"
        await self.push(
            "error",
            error={"code": "subscription_limit", "message": "usage limit"},
        )


@pytest.mark.parametrize("negotiated", [False, True], ids=["pin", "conditional"])
def test_limited_wake_ends_without_abort_or_reply(tmp_path, negotiated):
    """A limited wake turn has no owner: no abort, no switch, no reply, and the
    queued event is sent next instead of waiting for the reset."""

    async def check(peer, path):
        if negotiated:
            peer.optional = [ABORT_EXPECTED]
        main = await MainThread.open()
        await open_root(peer, path, main)
        peer.read_all.clear()
        peer.history.extend(main_wake("wake")[:-2])  # open: no reply, no end
        peer.running_turn = True
        item = await main.enqueue(inbound("next", channel="imessage"))
        task = asyncio.create_task(
            runner_for(await MainThread.open(), path).run(until_idle())
        )
        try:
            await within(peer.read_all.wait())
            peer.read_all.clear()
            peer.history.extend(ended_turn("wake", "error"))
            peer.running_turn = False
            await peer.limited_wake("wake")
            await within(task)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert peer.read_all.is_set(), "the error ends the wake; replay reads it"
        assert aborts(peer) == []
        assert not [m for m, _ in peer.calls if m == "account_switch"]
        assert peer.sends == [item.delivery_id]
        assert outbound() == [
            {"event_id": item.id, "channel": "imessage", "payload": "input next"}
        ], "no reply for the wake, one for the event"
        assert (await main.checkpoint())["block"] is None

    run_peer(tmp_path, check, LimitedWakePeer)


def test_limited_wake_before_a_running_delivery_aborts_only_its_hold(tmp_path):
    """A send queued behind a limited wake: the wake's limit names no delivery,
    so the one conditional abort is for the delivery's own held turn."""

    async def check(peer, path):
        peer.optional = [ABORT_EXPECTED]
        main = await MainThread.open()
        await open_root(peer, path, main)
        peer.read_all.clear()
        item = await main.enqueue(inbound("queued", channel="imessage"))
        await main.claim_next()
        turn = f"delivery-{item.delivery_id}"
        peer.delivered.add(item.delivery_id)
        peer.running_turn = True
        peer.history.extend(main_wake("wake")[:-2])  # open: no reply, no end
        peer.on_abort = lambda: peer.history.extend(ended_turn(turn, "user_stop"))
        task = asyncio.create_task(
            runner_for(await MainThread.open(), path).run(until_idle())
        )
        try:
            await within(peer.read_all.wait())
            peer.read_all.clear()
            peer.history.extend(
                [*ended_turn("wake", "error"), *delivery_rows(turn, item.delivery_id)]
            )
            await peer.limited_wake("wake")
            await within(peer.read_all.wait())
            assert aborts(peer) == [], "the wake's limit aborts nothing"
            await peer.push("user_message", delivery_id=item.delivery_id, mode="send")
            await peer.push(
                "turn_start", data={"turn": 2, "cause": None, "turn_id": turn}
            )
            await peer.push(
                "account_limit",
                data={
                    "account": "codex:default",
                    "action": "accounts",
                    "reset_local": "dec 21 01:00 est",
                    "reset_known": True,
                },
            )
            await within(task)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert aborts(peer) == [
            {"scope": "foreground", "expected_delivery_id": item.delivery_id}
        ], "one abort, for the delivery's held turn"
        assert outbound() == [
            {
                "event_id": item.id,
                "channel": "imessage",
                "payload": "out of usage until dec 21 01:00 est",
            }
        ]
        assert (await main.checkpoint())["block"] is None

    run_peer(tmp_path, check, LimitedWakePeer)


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
                    "reset_known": True,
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
            ["stopped from web"] if requester == "web" else ["stopped"]
        )
        assert (await main.ended(item.id))["requested_by"] == requester

    run_peer(tmp_path, check, HoldPeer)
