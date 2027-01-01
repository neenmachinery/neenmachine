"""Resident provider sync and usage recovery over the pinned socket interface."""

import asyncio
import time
from contextlib import closing

import pytest
from nm_core.agent import ABORT_EXPECTED
from nm_core.db import connect
from nm_svc_agent import zeta_client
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


@pytest.fixture(autouse=True)
def short_failover_grace(monkeypatch):
    """A true hold stops the turn once zeta's failover grace ends; keep it short."""
    monkeypatch.setattr(zeta_client, "FAILOVER_GRACE_SECONDS", 0.2, raising=False)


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
        self.limited = False  # the next send holds at a subscription limit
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
        if method == "send" and self.limited:
            self.limited = False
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


def test_usage_limit_sends_one_notice_then_the_next_event(tmp_path):
    """A limit with no account to move to: one notice, no retry, and the
    queued event runs next."""

    async def check(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        first = await main.enqueue(inbound("first", channel="imessage"))
        second = await main.enqueue(inbound("second", stamp=1))
        peer.limited = True
        await runner_for(main, path).run(until_idle())
        assert not [m for m, _ in peer.calls if m == "account_switch"]
        assert peer.sends == [first.delivery_id, second.delivery_id]
        out = await main.next_outbound("imessage")
        assert owner(out) == first.id
        assert out.payload == "out of usage until dec 22 09:30 pst"
        await main.ack_outbound("imessage", out.id)
        await runner_for(main, path).run(until_idle())
        assert await main.next_outbound("imessage") is None
        assert [
            r["text"]
            for r in rows(
                "SELECT text FROM messages WHERE role='assistant' AND state IS NULL ORDER BY rowid"
            )
        ] == ["input second"]

    run_peer(tmp_path, check, AccountPeer)


@pytest.mark.parametrize("channel", ["imessage", "web"])
def test_usage_limit_after_a_reply_keeps_that_reply(tmp_path, channel):
    """A limit in a later request of a turn: its text is the one reply."""

    async def check(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("first", channel=channel))
        peer.limited = True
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
        peer.limited = True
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
        peer.limited = True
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


class HoldPeer(StopPeer, AccountPeer):
    """zeta: a subscription limit holds a delivery's turn until its reset.

    Each send holds its turn open. `joined` is set by each history join
    after a send.
    """

    def __init__(self):
        super().__init__()
        self.joined = asyncio.Event()

    def apply(self, method, params):
        if method == "send":
            self.joined.clear()
        if method == "session_history_and_subscribe":
            self.joined.set()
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


def hold_frames(delivery, account="anthropic:default", reset="dec 21 01:00 est"):
    """zeta's live frames of a delivery turn held at a subscription limit: the
    hold notice, then the spent account (account_failover_v1 comes after)."""
    turn = f"delivery-{delivery}"
    return [
        ("user_message", {"delivery_id": delivery, "mode": "send"}),
        ("turn_start", {"data": {"turn": 1, "cause": None, "turn_id": turn}}),
        (
            "retry",
            {
                "data": {
                    "kind": "provider_rate_limit_hold",
                    "limit": "subscription",
                    "account": account,
                    "reset_known": True,
                }
            },
        ),
        (
            "account_limit",
            {"data": {"account": account, "reset_local": reset, "reset_known": True}},
        ),
    ]


@pytest.mark.parametrize("record", [False, True], ids=["bare", "held-record"])
@pytest.mark.parametrize("negotiated", [False, True], ids=["pin", "conditional"])
def test_held_usage_limit_is_aborted_with_one_notice(tmp_path, negotiated, record):
    """A true hold (no failover: every account is spent) never blocks the
    queue: once the failover grace ends, abort it and text the notice once.

    With the held-attempt record the outcome is the same: one text, and the
    record is neither a reply nor a second notice."""

    async def check(peer, path):
        if negotiated:
            peer.optional = [ABORT_EXPECTED]
        peer.account = "anthropic:default"
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("held", channel="imessage"))
        peer.on_abort = lambda: peer.history.extend(
            [
                *([held_record(peer.sends[-1], peer.account)] if record else []),
                *ended_turn(f"delivery-{peer.sends[-1]}", "user_stop"),
            ]
        )
        runner = runner_for(await MainThread.open(), path)
        task = asyncio.create_task(runner.run(until_idle()))
        try:
            await within(peer.sent.wait())
            await within(peer.joined.wait())
            for event, fields in hold_frames(peer.sends[-1]):
                await peer.push(event, **fields)
            await within(task)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert [m for m, _ in peer.calls].count("abort") == 1
        assert not [m for m, _ in peer.calls if m == "account_switch"]
        assert peer.sends == [item.delivery_id], "no retry"
        out = await main.next_outbound("imessage")
        assert owner(out) == item.id
        assert out.payload == "out of usage until dec 21 01:00 est"
        await main.ack_outbound("imessage", out.id)
        assert await main.next_outbound("imessage") is None
        assert (await main.checkpoint())["block"] is None
        assert (await main.ended(item.id))["reason"] == "account_limit"
        assert not rows(
            "SELECT text FROM messages WHERE role='assistant' AND state IS NULL"
        ), "the held record is not a reply"

    run_peer(tmp_path, check, HoldPeer)


def failover_frame(agent=None):
    """zeta's `account_failover`: the root's (no `agent_instance_id`) or a
    child's, whose move says nothing about the root's hold."""
    return {
        **({"agent_instance_id": agent} if agent else {}),
        "data": {
            "cause": "usage_limit",
            "class": None,
            "from_account": "anthropic:default",
            "to_account": "anthropic:work2",
            "from_model": "claude-opus-5",
            "to_model": "claude-opus-5",
        },
    }


def progress(text):
    return {"kind": "assistant", "delta": text}


# The grace these tests use, and when the hold ends inside it.
GRACE = 1.0
INSIDE_GRACE = 0.3


@pytest.mark.parametrize(
    "ends",
    [
        [("account_failover", failover_frame())],
        [("message_start", {}), ("assistant_delta", progress("back"))],
    ],
    ids=["root-failover", "same-account"],
)
def test_hold_that_ends_in_the_grace_keeps_the_turn(tmp_path, monkeypatch, ends):
    """The limit is no hold when it ends inside the grace: zeta moved the root
    to another account with room, or the provider answered again on the same
    account (a reset passed, a re-login, or zeta's `resumed` failover, which
    sends no frame). The turn goes on past the grace, is not aborted, and
    completes with its reply; the operator gets no usage notice."""
    monkeypatch.setattr(zeta_client, "FAILOVER_GRACE_SECONDS", GRACE, raising=False)

    async def check(peer, path):
        peer.optional = [ABORT_EXPECTED]
        peer.account = "anthropic:default"
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("moved"))
        turn = f"delivery-{item.delivery_id}"
        runner = runner_for(await MainThread.open(), path)
        task = asyncio.create_task(runner.run(until_idle()))
        try:
            await within(peer.sent.wait())
            await within(peer.joined.wait())
            for event, fields in hold_frames(item.delivery_id):
                await peer.push(event, **fields)
            await asyncio.sleep(INSIDE_GRACE)
            assert aborts(peer) == [], "a limit is no hold before the grace ends"
            for event, fields in ends:
                await peer.push(event, **fields)
            # Past the grace, the turn is still running: more output comes.
            await asyncio.sleep(GRACE)
            await peer.push("assistant_delta", **progress("more"))
            await asyncio.sleep(0.2)
            assert aborts(peer) == [], "the hold ended: nothing to stop"
            peer.history.extend(ended_turn(turn, "completed", "answer"))
            peer.running_turn = False
            await peer.push("agent_end")
            await within(task)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert aborts(peer) == []
        assert peer.sends == [item.delivery_id]
        assert (await main.ended(item.id))["reason"] == "completed"
        assert [
            r["text"]
            for r in rows(
                "SELECT text FROM messages WHERE role='assistant' AND state IS NULL"
            )
        ] == ["answer"]
        assert outbound() == []

    run_peer(tmp_path, check, HoldPeer)


def background_tool_end():
    """zeta's root `tool_end` for a finished root-owned background child: no
    `agent_instance_id`, sent at any time, also while the root is held."""
    return {
        "data": {
            "notification_id": "note-1",
            "tool_call_id": "call-1",
            "tool_name": "agent",
            "result": {"content": "child done"},
        }
    }


@pytest.mark.parametrize(
    "frame",
    [
        ("account_failover", failover_frame("child-1")),
        ("tool_end", background_tool_end()),
    ],
    ids=["child-failover", "root-background-tool-end"],
)
def test_frame_in_the_grace_keeps_the_root_hold(tmp_path, monkeypatch, frame):
    """A child's failover (it names its `agent_instance_id`) or the root
    `tool_end` of a finished background child inside the grace does not end
    the root's hold: no model output came. Once the grace ends the runner
    stops the held turn and texts the usage notice once."""
    monkeypatch.setattr(zeta_client, "FAILOVER_GRACE_SECONDS", GRACE, raising=False)

    async def check(peer, path):
        peer.optional = [ABORT_EXPECTED]
        peer.account = "anthropic:default"
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(inbound("held", channel="imessage"))
        peer.on_abort = lambda: peer.history.extend(
            ended_turn(f"delivery-{peer.sends[-1]}", "user_stop")
        )
        runner = runner_for(await MainThread.open(), path)
        task = asyncio.create_task(runner.run(until_idle()))
        try:
            await within(peer.sent.wait())
            await within(peer.joined.wait())
            for event, fields in hold_frames(item.delivery_id):
                await peer.push(event, **fields)
            await asyncio.sleep(INSIDE_GRACE)
            await peer.push(frame[0], **frame[1])
            await within(task)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert len(aborts(peer)) == 1
        out = await main.next_outbound("imessage")
        assert owner(out) == item.id
        assert out.payload == "out of usage until dec 21 01:00 est"
        await main.ack_outbound("imessage", out.id)
        assert await main.next_outbound("imessage") is None
        assert (await main.ended(item.id))["reason"] == "account_limit"

    run_peer(tmp_path, check, HoldPeer)


def test_model_output_after_the_grace_keeps_the_notice(tmp_path):
    """Root model output that arrives once the grace has ended is too late:
    the runner has already stopped the held turn, so the frame neither clears
    the limit nor drops the usage notice."""

    async def check(peer, path):
        peer.optional = [ABORT_EXPECTED]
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
            for event, fields in hold_frames(item.delivery_id):
                await peer.push(event, **fields)
            await within(aborted.wait())
            # The provider answers just after the runner stopped the hold.
            await peer.push("message_start")
            await peer.push("assistant_delta", **progress("late"))
            await asyncio.sleep(0.1)
            peer.abort_end.set()
            await within(task)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert len(aborts(peer)) == 1
        out = await main.next_outbound("imessage")
        assert out is not None, "the late output dropped the usage notice"
        assert owner(out) == item.id
        assert out.payload == "out of usage until dec 21 01:00 est"
        await main.ack_outbound("imessage", out.id)
        assert await main.next_outbound("imessage") is None
        assert (await main.ended(item.id))["reason"] == "account_limit"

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
