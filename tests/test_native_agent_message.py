"""NM-262: the agent texts only through `message`; a silent text turn gets one
host notice; host events queue through `enqueue_host_event`."""

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from nm_core.db import connect
from nm_svc_agent import main_thread, message_tool
from nm_svc_agent.main_thread import MainThread, ReplayTurn
from nm_svc_agent.steps import Call
from test_native_agent_imessage import FakeLinq, chat, setup, text_event, within
from test_native_agent_main_thread import inbound as web_event
from test_native_agent_main_thread import rows
from test_native_agent_media import runner_for_writes


@pytest.fixture(autouse=True)
def _enabled(monkeypatch):
    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")


async def send(service, text):
    validated = message_tool.prepare({"text": text})
    return await runner_for_writes(service)._mutate(validated, ["h"])


def message_call(n, replies_before, value, *, is_error=False):
    content = {"error": {"code": "x"}} if is_error else {"ok": True, "receipt": value}
    return Call(
        replies_before,
        f"message-{n}",
        "nm__message",
        {"text": "x"},
        is_error,
        "error" if is_error else "done",
        {"content": json.dumps(content)},
    )


def delivery(event_id):
    return rows("SELECT delivery_id FROM main_thread_events WHERE id=?", (event_id,))[
        0
    ]["delivery_id"]


async def run_turn(
    main,
    event_id,
    replies,
    steps=(),
    terminal="completed",
    cursor=None,
    usage_limit=None,
):
    if (await main.active()) is None:
        await main.claim_next()
    await main.transition(event_id, "running")
    turn = ReplayTurn(
        f"t-{event_id}",
        terminal,
        delivery(event_id),
        replies,
        steps=steps,
        usage_limit=usage_limit,
    )
    await main.project("root", cursor, [turn], turn.id)
    return turn


def host_events():
    return rows(
        "SELECT external_message_id AS key,state,context FROM main_thread_events "
        "WHERE channel='host' ORDER BY seq"
    )


def texted_rows():
    return rows(
        "SELECT text FROM messages WHERE role='assistant' AND state='sent' "
        "ORDER BY rowid"
    )


async def drain(adapter, clock, times=4):
    for _ in range(times):
        await adapter.drain()
        clock.advance(seconds=3)


# message from each kind of turn


def test_a_text_turn_texts_only_its_message_never_its_final_reply():
    async def check():
        main, service, adapter, linq, clock = await setup()
        event = await text_event(adapter, linq, clock)
        await main.claim_next()
        await main.transition(event, "running")
        value = await send(service, "the answer")
        assert set(value) == {"id", "attachments"}
        audit = rows("SELECT type,tool,result FROM audit_events ORDER BY rowid")
        assert audit == [
            {"type": "dispatched", "tool": "message", "result": None},
            {"type": "result", "tool": "message", "result": "done"},
        ]
        steps = (message_call(1, 1, value),)
        await run_turn(main, event, (("r1", "looking"), ("r2", "final")), steps)
        assert rows("SELECT id,event_id FROM main_thread_messages") == [
            {"id": value["id"], "event_id": event}
        ]
        assert rows("SELECT * FROM main_thread_outbound") == []
        shown = rows(
            "SELECT text,state FROM messages WHERE role='assistant' ORDER BY rowid"
        )
        assert shown == [
            {"text": "looking", "state": None},
            {"text": "the answer", "state": "sent"},
            {"text": "final", "state": None},
        ]
        await drain(adapter, clock)
        assert linq.texts() == ["the answer"]
        assert await main.next_outbound("imessage") is None
        assert host_events() == []

    asyncio.run(within(check()))


def test_a_wake_turn_message_is_one_row_and_one_send():
    """The incident: background work started by a text finishes in a wake."""

    async def check():
        main, service, adapter, linq, clock = await setup()
        event = await text_event(adapter, linq, clock)
        await main.claim_next()
        await main.transition(event, "running")
        await send(service, "on it")
        await run_turn(main, event, (("r", "started"),), ())
        await drain(adapter, clock)
        assert linq.texts() == ["on it"]
        # The wake runs with no active event.
        assert await main.active() is None
        value = await send(service, "done: 3 files")
        wake = ReplayTurn(
            "w1", "completed", None, (("w", "finished"),), (message_call(1, 1, value),)
        )
        await main.project("root", f"t-{event}", [wake], "w1")
        assert rows("SELECT event_id FROM main_thread_messages ORDER BY seq") == [
            {"event_id": event},
            {"event_id": None},
        ]
        assert [r["text"] for r in texted_rows()] == ["on it", "done: 3 files"]
        await drain(adapter, clock)
        assert linq.texts() == ["on it", "done: 3 files"]
        assert await main.next_outbound("imessage") is None

    asyncio.run(within(check()))


@pytest.mark.parametrize("kind", ["web", "host"])
def test_a_web_or_host_turn_message_is_one_row(kind):
    async def check():
        main, service, adapter, linq, clock = await setup()
        if kind == "web":
            item = await main.enqueue(web_event("w"))
        else:
            item = await main.enqueue_host_event("watcher", {"pr": 1}, "watch:1")
        await main.claim_next()
        await main.transition(item.id, "running")
        value = await send(service, f"from {kind}")
        await run_turn(main, item.id, (("r", "reply"),), (message_call(1, 1, value),))
        assert rows("SELECT text,event_id FROM main_thread_messages") == [
            {"text": f"from {kind}", "event_id": item.id}
        ]
        await drain(adapter, clock)
        assert linq.texts() == [f"from {kind}"]
        assert not [h for h in host_events() if h["key"].startswith("notice:")]

    asyncio.run(within(check()))


def test_with_two_direct_chats_a_message_goes_to_the_newest_text_chat():
    async def check():
        other = "ffffffff-1111-4222-8333-444455556666"
        linq = FakeLinq()
        linq.chats.append(chat(id=other))
        linq.messages[other] = []
        main, service, adapter, _, clock = await setup(linq)
        clock.advance(minutes=1)
        linq.inbound(1, at=clock())
        clock.advance(minutes=1)
        linq.inbound(2, at=clock(), chat_id=other)
        await adapter.poll()
        assert await main.latest_text_chat() == other
        await send(service, "to the newest chat")
        await drain(adapter, clock)
        sent = [c for c, text in linq.sent.values() if text == "to the newest chat"]
        assert sent == [other]

    asyncio.run(within(check()))


# the forgot-to-reply notice


def test_a_silent_text_turn_queues_one_notice_across_replay_and_restart():
    async def check():
        main, _service, adapter, linq, clock = await setup()
        event = await text_event(adapter, linq, clock)
        turn = await run_turn(main, event, (("r", "answered on the web only"),))
        assert [(h["key"], h["state"]) for h in host_events()] == [
            (f"notice:{event}", "queued")
        ]
        context = json.loads(host_events()[0]["context"])
        assert context["kind"] == main_thread.NOTICE_KIND
        assert context["payload"]["event_id"] == event
        # A replay and a restart decide the same way: still one notice.
        await main.project("root", turn.id, [turn], turn.id)
        await main.project("root", turn.id, [turn], turn.id)
        restarted = await MainThread.open()
        await restarted.project("root", turn.id, [turn], turn.id)
        assert len(host_events()) == 1
        await drain(adapter, clock)
        assert linq.texts() == [], "a notice is never texted"
        # The notice runs as the next delivery; silent too: recorded, no loop.
        notice = await main.claim_next()
        assert (
            notice.id
            == rows("SELECT id FROM main_thread_events WHERE channel='host'")[0]["id"]
        )
        await run_turn(main, notice.id, (("n", "nothing to add"),), cursor=turn.id)
        assert len(host_events()) == 1
        assert rows("SELECT text FROM messages WHERE role='notice'") == [
            {"text": "the reminder turn ended without a message; nothing was texted"}
        ]
        await drain(adapter, clock)
        assert linq.texts() == []

    asyncio.run(within(check()))


def test_a_failed_message_call_still_gets_the_notice():
    async def check():
        main, _service, adapter, linq, clock = await setup()
        event = await text_event(adapter, linq, clock)
        steps = (message_call(1, 0, None, is_error=True),)
        await run_turn(main, event, (("r", "tried"),), steps, terminal="error")
        assert [h["key"] for h in host_events()] == [f"notice:{event}"]

    asyncio.run(within(check()))


def test_the_notice_is_outside_the_host_share():
    async def check():
        main, _service, adapter, linq, clock = await setup()
        event = await text_event(adapter, linq, clock)
        for n in range(100):
            receipt = await main.enqueue_host_event("watch_hit", {}, f"watch:{n}")
            assert receipt.state == "accepted"
        await run_turn(main, event, (("r", "only on the web"),))
        assert host_events()[-1]["key"] == f"notice:{event}", (
            "the reminder was refused by the host share"
        )
        # It still counts toward the daily event count.
        assert rows("SELECT accepted_events FROM main_thread_daily_admission") == [
            {"accepted_events": 102}
        ]

    asyncio.run(within(check()))


@pytest.mark.parametrize("terminal", ["user_stop", "interrupted"])
def test_a_stopped_or_interrupted_text_turn_gets_no_notice(terminal):
    async def check():
        main, service, adapter, linq, clock = await setup()
        event = await text_event(adapter, linq, clock)
        await main.claim_next()
        if terminal == "user_stop":
            assert await service.abort(event, channel="web")
        await run_turn(main, event, (("r", "partial"),), terminal=terminal)
        assert host_events() == []

    asyncio.run(within(check()))


def imessage_outbound():
    return [
        (r["event_id"], r["payload"])
        for r in rows(
            "SELECT event_id,payload FROM main_thread_outbound "
            "WHERE channel='imessage' ORDER BY seq"
        )
    ]


def test_account_limit_after_reply_still_texts_limit_notice():
    """Replies stay on the web: the limit notice is the phone's only word."""

    async def check():
        main, _service, adapter, linq, clock = await setup()
        event = await text_event(adapter, linq, clock)
        limit = main_thread.UsageLimit("limit reached")
        await run_turn(
            main, event, (("r", "partial answer"),), terminal="error", usage_limit=limit
        )
        assert imessage_outbound() == [(event, "limit reached")]
        state = rows(
            "SELECT state,reason FROM main_thread_events "
            "JOIN main_thread_terminals ON event_id=id WHERE id=?",
            (event,),
        )
        assert state == [{"state": "failed", "reason": "account_limit"}]
        assert host_events() == [], "a host failure notice, not a reminder"
        await drain(adapter, clock)
        assert linq.texts() == ["limit reached"]

    asyncio.run(within(check()))


def test_disconnect_after_reply_still_texts_failure_notice():
    async def check():
        main, _service, adapter, linq, clock = await setup()
        event = await text_event(adapter, linq, clock)
        await run_turn(main, event, (("r", "partial answer"),), terminal="disconnect")
        assert imessage_outbound() == [(event, main_thread.FAILURE_NOTICE)]
        assert host_events() == []

    asyncio.run(within(check()))


def test_joined_texts_get_one_notice_for_the_head():
    async def check():
        main, _service, adapter, linq, clock = await setup()
        head = await text_event(adapter, linq, clock, 1)
        await text_event(adapter, linq, clock, 2)
        await main.claim_next()
        await run_turn(main, head, (("r", "web only"),))
        assert [h["key"] for h in host_events()] == [f"notice:{head}"]

    asyncio.run(within(check()))


# enqueue_host_event


def test_enqueue_host_event_dedupes_admits_and_runs_in_fifo(monkeypatch):
    async def check():
        main, *_ = await setup()
        web = await main.enqueue(web_event("first"))
        host = await main.enqueue_host_event("watcher", {"pr": 7}, "watch:7")
        assert host.state == "accepted" and host.delivery_id
        assert await main.enqueue_host_event("watcher", {"pr": 8}, "watch:7") == host
        assert len(host_events()) == 1
        # The queue runs in send order; a host event is sent when it is queued.
        sent = datetime.now(UTC) + timedelta(seconds=1)
        later = await main.enqueue(replace(web_event("later"), sent_at=sent))
        claimed = []
        for _ in range(3):
            item = await main.claim_next()
            claimed.append(item.id)
            if item.id == host.id:
                context = main_thread.host_context(item)
            await main.transition(item.id, "running")
            await main.transition(item.id, "completed", "completed")
        assert claimed == [web.id, host.id, later.id]
        assert context["data"]["host_event"] == {
            "kind": "watcher",
            "payload": {"pr": 7},
        }
        assert "reply" not in context["data"]
        monkeypatch.setattr(main_thread, "EVENT_LIMIT", 3)
        refused = await main.enqueue_host_event("watcher", {}, "watch:9")
        assert (refused.state, refused.reason) == ("refused", "daily_event_limit")
        assert len(host_events()) == 1
        # A refusal writes nothing: the same key can be accepted later.
        monkeypatch.setattr(main_thread, "EVENT_LIMIT", 10)
        again = await main.enqueue_host_event("watcher", {}, "watch:9")
        assert again.state == "accepted"

    asyncio.run(within(check()))


def test_host_events_never_use_the_operators_share_of_admission():
    async def check():
        main, *_ = await setup()
        for n in range(100):
            receipt = await main.enqueue_host_event("watch_hit", {}, f"watch:{n}")
            assert receipt.state == "accepted"
        refused = await main.enqueue_host_event("watch_hit", {}, "watch:100")
        assert (refused.state, refused.reason) == ("refused", "host_event_limit")
        assert len(host_events()) == 100
        web = await main.enqueue(web_event("still mine"))
        assert web.state == "accepted"
        assert rows("SELECT accepted_events FROM main_thread_daily_admission") == [
            {"accepted_events": 101}
        ]

    asyncio.run(within(check()))


# schema


def test_open_drops_the_removed_routing_tables():
    async def check():
        await MainThread.open()
        with closing(connect("agent")) as db:
            for table in main_thread._DROPPED:
                db.execute(f"CREATE TABLE IF NOT EXISTS {table} (id TEXT)")
                db.execute(f"INSERT INTO {table} VALUES ('old')")
            db.commit()
        await MainThread.open()
        with closing(connect("agent")) as db:
            for table in main_thread._DROPPED:
                with pytest.raises(sqlite3.OperationalError, match="no such table"):
                    db.execute(f"SELECT * FROM {table}")

    asyncio.run(within(check()))


# negotiation


def test_the_runner_attaches_to_an_engine_without_notification_context(tmp_path):
    from test_native_agent_main_runner import (
        MainPeer,
        open_root,
        run_peer,
        runner_for,
        until_idle,
    )

    async def check(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        item = await main.enqueue(web_event("hello"))
        await runner_for(main, path).run(until_idle())
        hello = next(params for method, params in peer.calls if method == "hello")
        assert not [f for f in hello["features"] if "notification_context" in f]
        assert not [f for f in peer.extra_features if "notification_context" in f]
        assert peer.sends == [item.delivery_id]
        assert (await main.ended(item.id))["reason"] == "completed"

    run_peer(tmp_path, check, MainPeer)


# proof (a): the incident end to end through the runner and the adapter


def test_a_wake_after_a_text_texts_once_and_a_silent_text_gets_one_notice(tmp_path):
    from nm_svc_agent.imessage import IMessageAdapter
    from nm_svc_agent.main_service import MainThreadService
    from test_native_agent_imessage import ENV, Clock, FakeLinq
    from test_native_agent_main_runner import (
        MainPeer,
        main_reply,
        main_wake,
        open_root,
        run_peer,
        runner_for,
        tool_result,
        tool_use,
        until_idle,
    )

    class SpawnPeer(MainPeer):
        """The first text's turn starts a background child and says so."""

        def apply(self, method, params):
            result = super().apply(method, params)
            if method == "send" and len(self.sends) == 1:
                turn = f"delivery-{self.sends[0]}"
                self.history[-2:-1] = [
                    tool_use("spawn", "agent", {"task": "count files"}),
                    tool_result("spawn", content="child_run_started run-1"),
                    main_reply(turn, "started a child"),
                ]
            return result

    async def check(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        first = await main.enqueue(web_event("count my files", channel="imessage"))
        await runner_for(main, path).run(until_idle())
        assert [r["text"] for r in rows("SELECT text FROM main_thread_messages")] == [
            "input count my files"
        ]
        # The child finishes: zeta wakes the root, and the wake calls message().
        receipt = "f" * 32
        with closing(connect("agent")) as db:
            db.execute(
                "INSERT INTO main_thread_messages(id,text,created_at) VALUES (?,?,?)",
                (receipt, "done: 3 files", "2026-01-01T00:01:00"),
            )
            db.commit()
        wake = main_wake("wake")
        wake[-2:-1] = [
            tool_use("m1", "nm__message", {"text": "done: 3 files"}),
            tool_result(
                "m1", content=json.dumps({"ok": True, "receipt": {"id": receipt}})
            ),
            main_reply("wake", "texted the result"),
        ]
        peer.history.extend(wake)
        await runner_for(main, path).run(until_idle())
        # The wake was projected: its reply, and its message marked as texted.
        shown = rows(
            "SELECT text,state FROM messages WHERE role='assistant' ORDER BY rowid"
        )
        assert shown[-2:] == [
            {"text": "done: 3 files", "state": "sent"},
            {"text": "texted the result", "state": None},
        ]
        assert {"text": "started a child", "state": None} in shown
        assert not rows("SELECT * FROM main_thread_outbound")
        # A text turn that ends silent: one notice, run as the next delivery.
        peer.texts = False
        second = await main.enqueue(
            web_event("and the size?", stamp=1, channel="imessage")
        )
        await runner_for(main, path).run(until_idle())
        notice = rows(
            "SELECT id,delivery_id FROM main_thread_events WHERE channel='host'"
        )
        assert len(notice) == 1
        assert peer.sends == [
            first.delivery_id,
            second.delivery_id,
            notice[0]["delivery_id"],
        ]
        assert (await main.ended(notice[0]["id"]))["reason"] == "completed"
        assert rows("SELECT text FROM messages WHERE role='notice'") == [
            {"text": "the reminder turn ended without a message; nothing was texted"}
        ]
        # The adapter texts exactly the two messages, once each.
        linq, clock = FakeLinq(), Clock()
        service = await MainThreadService.open(main, "/nonexistent/zeta.sock")
        adapter = IMessageAdapter(
            service, environ=ENV, transport=linq, sleep=lambda _: None, now=clock
        )
        await adapter.poll()
        await drain(adapter, clock)
        await drain(adapter, clock)
        assert linq.texts() == ["input count my files", "done: 3 files"]
        assert await main.next_outbound("imessage") is None

    run_peer(tmp_path, check, SpawnPeer)


def test_nm283_s2_prospective_aggregate_astral_and_media_limits_atomic_no_write():
    """NM-283 S2: directly test prospective aggregate helper with exact
    utf16_units('\\n\\n'.join(texts)) <= MAX_TEXT_UNITS, 10,000/10,001 astral
    boundary, 1 text + at most 99 media (10 per call), and atomic no-write refusal,
    while existing add_message behavior stays unchanged."""
    from nm_svc_agent.imessage_contract import (
        MAX_CALL_MEDIA,
        MAX_MESSAGE_PARTS,
        MAX_RELEASE_MEDIA,
        MAX_TEXT_UNITS,
        join_reply_texts,
        utf16_units,
    )
    from nm_svc_agent.main_thread import (
        ReplyRefused,
        ThreadInvariant,
        aggregate_refusal,
    )

    # Pure contract checks: exact UTF-16 code units, astral pairs, and part limits.
    assert MAX_TEXT_UNITS == 10_000
    assert MAX_MESSAGE_PARTS == 100
    assert MAX_RELEASE_MEDIA == 99
    assert MAX_CALL_MEDIA == 10
    assert utf16_units("😀") == 2
    assert utf16_units("😀" * 4998 + "\n\n" + "😀") == 10_000
    assert utf16_units("😀" * 4998 + "\n\n" + "😀a") == 10_001
    assert join_reply_texts(["a", "b", "c"]) == "a\n\nb\n\nc"
    assert aggregate_refusal(["😀" * 4998], "😀", 0, 0) is None
    assert aggregate_refusal(["😀" * 4998], "😀a", 0, 0) == "reply_text_too_long"
    assert aggregate_refusal(["a"], "b", 90, 9) is None
    assert aggregate_refusal(["a"], "b", 90, 10) == "reply_too_many_parts"
    assert aggregate_refusal(["a"], "b", 99, 0) is None
    assert aggregate_refusal(["a"], "b", 0, 11) == "too_many_attachments"
    assert aggregate_refusal([], "   ", 0, 0) == "empty_text"

    def media_items(prefix, count):
        return [
            {
                "artifact_id": f"{prefix}-{i}",
                "name": f"{prefix}-{i}.png",
                "mime": "image/png",
                "size": 100,
            }
            for i in range(count)
        ]

    async def check():
        main, _service, adapter, linq, clock = await setup()

        # Refuses when no active iMessage head exists.
        with pytest.raises(ThreadInvariant, match="active iMessage head"):
            await main.add_held_message("no head", None, [])

        # Existing add_message remains unchanged: creates no hold row and stays
        # directly on the legacy outbox.
        event1 = await text_event(adapter, linq, clock)
        await main.claim_next()
        await main.transition(event1, "running")
        unheld_id = await main.add_message("legacy direct", None, [])
        assert rows("SELECT * FROM main_thread_message_holds") == []
        assert (await main.next_outbound("imessage")).id == unheld_id
        assert await main.ack_outbound("imessage", unheld_id) is True

        # Exact 10,000 UTF-16 astral boundary across two held calls is accepted.
        first = "😀" * 4998
        m1 = await main.add_held_message(first, None, [])
        m2 = await main.add_held_message("😀", None, [])
        assert rows(
            "SELECT message_id,head_id FROM main_thread_message_holds ORDER BY rowid"
        ) == [
            {"message_id": m1, "head_id": event1},
            {"message_id": m2, "head_id": event1},
        ]
        await main.transition(event1, "completed", "completed")

        # Fresh head: 10,001 UTF-16 astral boundary is refused atomically (no writes).
        clock.advance(seconds=5)
        event2 = await text_event(adapter, linq, clock, n=2)
        await main.claim_next()
        await main.transition(event2, "running")
        m3 = await main.add_held_message(first, None, media_items("ok", 1))
        before_msgs = rows("SELECT id FROM main_thread_messages ORDER BY seq")
        before_holds = rows("SELECT message_id,head_id FROM main_thread_message_holds")
        before_media = rows("SELECT id FROM main_thread_message_media ORDER BY seq")
        with pytest.raises(ReplyRefused) as err:
            await main.add_held_message("😀a", None, media_items("bad", 1))
        assert err.value.code == "reply_text_too_long"
        assert rows("SELECT id FROM main_thread_messages ORDER BY seq") == before_msgs
        assert rows("SELECT message_id,head_id FROM main_thread_message_holds") == (
            before_holds
        )
        assert rows("SELECT id FROM main_thread_message_media ORDER BY seq") == (
            before_media
        )
        assert m3 in [r["id"] for r in before_msgs]
        await main.transition(event2, "completed", "completed")

        # Fresh head: 1 text + at most 99 media across calls (preserving 10/call max).
        clock.advance(seconds=5)
        event3 = await text_event(adapter, linq, clock, n=3)
        await main.claim_next()
        await main.transition(event3, "running")

        # Per-call limit (>10) refuses atomically.
        with pytest.raises(ReplyRefused) as err:
            await main.add_held_message(
                "too many in one call", None, media_items("c", 11)
            )
        assert err.value.code == "too_many_attachments"
        assert (
            rows("SELECT * FROM main_thread_message_holds WHERE head_id=?", (event3,))
            == []
        )

        for batch in range(9):
            await main.add_held_message(f"b{batch}", None, media_items(f"b{batch}", 10))
        await main.add_held_message("b9", None, media_items("b9", 9))
        held_media = rows(
            """SELECT a.id FROM main_thread_message_media a
            JOIN main_thread_message_holds h ON h.message_id=a.message_id
            WHERE h.head_id=?""",
            (event3,),
        )
        assert len(held_media) == 99

        # 100th media refuses atomically (no message, hold, or media row written).
        before_msgs = rows("SELECT id FROM main_thread_messages ORDER BY seq")
        before_holds = rows("SELECT message_id FROM main_thread_message_holds")
        before_media = rows("SELECT id FROM main_thread_message_media ORDER BY seq")
        with pytest.raises(ReplyRefused) as err:
            await main.add_held_message("one too many", None, media_items("over", 1))
        assert err.value.code == "reply_too_many_parts"
        assert rows("SELECT id FROM main_thread_messages ORDER BY seq") == before_msgs
        assert rows("SELECT message_id FROM main_thread_message_holds") == before_holds
        assert rows("SELECT id FROM main_thread_message_media ORDER BY seq") == (
            before_media
        )

        # Adding a text-only call with 99 media still fits (1 text + 99 media = 100).
        await main.add_held_message("text only fits", None, [])
        assert (
            len(
                rows(
                    "SELECT message_id FROM main_thread_message_holds WHERE head_id=?",
                    (event3,),
                )
            )
            == 11
        )

        # Non-iMessage active head cannot hold messages.
        await main.transition(event3, "completed", "completed")
        web = await main.enqueue(web_event("w-no-hold", stamp=20))
        await main.claim_next()
        await main.transition(web.id, "running")
        with pytest.raises(ThreadInvariant, match="active iMessage head"):
            await main.add_held_message("web cannot hold", None, [])

    asyncio.run(within(check()))
