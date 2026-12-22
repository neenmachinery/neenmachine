import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from fixtures.agent_pre_slice3_reader import _Database as LegacyDatabase
from nm_core.db import connect, transaction
from nm_svc_agent.conversations import insert_conversation, message
from nm_svc_agent.main_thread import (
    MESSAGE_PRESENTATION,
    ChannelEvent,
    MainThread,
    Presentation,
    ReplayTurn,
    StopRefused,
    ThreadInvariant,
)


def rows(sql, params=()):
    with closing(connect("agent")) as db:
        return [dict(row) for row in db.execute(sql, params)]


def legacy_conversation(title, id=None, *, archived=False, session=None, value=None):
    from uuid import uuid4

    LegacyDatabase.initialize()
    id = id or uuid4().hex
    with closing(connect("agent")) as db, transaction(db, write=True):
        insert_conversation(db, id, title)
        db.execute(
            "UPDATE conversations SET archived_at=?,zeta_session=? WHERE id=?",
            ("2020-01-01T00:00:00Z" if archived else None, session, id),
        )
        if value:
            LegacyDatabase._put(db, id, value)
    return id


def test_open_archives_history_and_old_writer_can_still_open():
    async def check():
        active, archived = [
            legacy_conversation(
                title,
                archived=bool(index),
                session=f"legacy-session-{index}",
                value=message(f"message-{index}", "assistant", "Legacy content"),
            )
            for index, title in enumerate(("Open history", "Archived history"))
        ]
        before = rows("SELECT * FROM conversations ORDER BY id")
        messages = rows("SELECT * FROM messages ORDER BY rowid")
        assert len(messages) == 2
        assert not rows("SELECT name FROM sqlite_master WHERE name='main_thread'")

        main = await MainThread.open()
        archived_after = rows(
            "SELECT * FROM conversations WHERE id<>? ORDER BY id",
            (main.conversation_id,),
        )
        for original, migrated in zip(before, archived_after, strict=True):
            assert migrated["archived_at"]
            if original["archived_at"]:
                assert migrated["archived_at"] == original["archived_at"]
            assert migrated | {"archived_at": original["archived_at"]} == original
        assert rows("SELECT * FROM messages ORDER BY rowid") == messages
        assert (await MainThread.open()).conversation_id == main.conversation_id
        assert (
            rows(
                "SELECT * FROM conversations WHERE id<>? ORDER BY id",
                (main.conversation_id,),
            )
            == archived_after
        )

        # Reopen through the unchanged pre-cutover writer without dropping any data.
        LegacyDatabase.initialize()
        rolled_back = LegacyDatabase()
        for conv in (active, archived):
            assert rolled_back.detail(conv)["messages"][0]["text"] == "Legacy content"
        new_legacy = legacy_conversation("Created during rollback")
        assert (await MainThread.open()).conversation_id == main.conversation_id
        assert rolled_back.row(new_legacy)["archived_at"]
        assert rows("SELECT * FROM messages ORDER BY rowid") == messages
        assert not rows("PRAGMA foreign_key_check")

    asyncio.run(check())


def test_archive_failure_rolls_back_singleton_creation():
    async def check():
        legacy = legacy_conversation("Legacy history")
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute("""CREATE TRIGGER fail_archive BEFORE UPDATE OF archived_at ON conversations
                          BEGIN SELECT raise(ABORT, 'injected archive failure'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="injected archive failure"):
            await MainThread.open()
        assert rows("SELECT id,archived_at FROM conversations") == [
            {"id": legacy, "archived_at": None}
        ]
        assert not rows("SELECT name FROM sqlite_master WHERE name='main_thread'")
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute("DROP TRIGGER fail_archive")
        assert (await MainThread.open()).conversation_id != legacy
        assert LegacyDatabase().row(legacy)["archived_at"]

    asyncio.run(check())


def test_concurrent_open_creates_exactly_one_main_on_empty_database():
    async def check():
        attempts = await asyncio.wait_for(
            asyncio.gather(*(MainThread.open() for _ in range(50))), timeout=10
        )
        assert (
            len(
                {
                    point["operation_id"]
                    for point in await asyncio.gather(
                        *(store.checkpoint() for store in attempts)
                    )
                }
            )
            == 1
        )
        id = attempts[0].conversation_id
        assert {store.conversation_id for store in attempts} == {id}
        assert rows("SELECT singleton,conversation_id FROM main_thread") == [
            {"singleton": 1, "conversation_id": id}
        ]
        assert rows("SELECT id,archived_at,zeta_session FROM conversations") == [
            {"id": id, "archived_at": None, "zeta_session": None}
        ]

    asyncio.run(check())


def test_channels_share_main_and_outbound_replay_keeps_original_owner():
    async def check():
        main = await MainThread.open()
        web = ChannelEvent(
            channel="web",
            external_thread="thread",
            external_message_id="event",
            text="web input",
            sent_at=datetime(2026, 1, 1, 1, tzinfo=timezone(timedelta(hours=1))),
            presentation=Presentation(format="markdown", verbosity="normal"),
        )
        imessage = replace(
            web,
            channel="imessage",
            text="text input",
            presentation=Presentation(
                format="plain_text", verbosity="short", max_chunk_chars=600
            ),
        )
        w, i, duplicate = await asyncio.wait_for(
            asyncio.gather(
                main.enqueue(web), main.enqueue(imessage), main.enqueue(web)
            ),
            timeout=10,
        )
        assert w == duplicate
        assert w.id != i.id and w.delivery_id != i.delivery_id
        assert w.conversation_id == i.conversation_id == main.conversation_id
        assert w.state == i.state == "accepted"
        stored = rows(
            "SELECT channel, text, sent_at FROM main_thread_events ORDER BY channel"
        )
        assert stored == [
            {
                "channel": event.channel,
                "text": event.text,
                "sent_at": datetime(2026, 1, 1, tzinfo=UTC).isoformat(
                    timespec="microseconds"
                ),
            }
            for event in (imessage, web)
        ]
        await bind_fixture(main)
        replies_by_id = {
            w.id: (("w", "web payload"),),
            i.id: (("i", "text payload"), ("i2", "another reply")),
        }
        for n in range(2):
            receipt = await main.claim_next()
            replies = replies_by_id.pop(receipt.id)
            await main.transition(receipt.id, "running")
            if receipt.id == i.id:  # the text turn texts with message()
                for _, text in replies:
                    await main.add_message(text, None, [])
            old = None if n == 0 else "0"
            await main.project(
                "root",
                old,
                [ReplayTurn(str(n), "completed", receipt.delivery_id, replies)],
                str(n),
            )

        # Even a future DB writer cannot attach a different channel to an accepted event.
        with (
            closing(connect("agent")) as db,
            pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"),
            transaction(db, write=True),
        ):
            db.execute(
                "INSERT INTO main_thread_outbound(id,event_id,channel,payload) VALUES (?,?,?,?)",
                ("wrong-owner", i.id, "web", "not routed"),
            )

        main = await MainThread.open()
        assert (
            await main.enqueue(
                replace(imessage, text="retry", presentation=web.presentation)
            )
            == i
        )
        # The web transcript is the web delivery: no web outbound rows.
        assert await main.next_outbound("web") is None
        text_out = await main.next_outbound("imessage")
        assert text_out.payload == "text payload"
        assert text_out.presentation == MESSAGE_PRESENTATION
        assert not await main.ack_outbound("web", text_out.id)
        assert await main.ack_outbound("imessage", text_out.id)
        assert await main.ack_outbound("imessage", text_out.id)
        main = await MainThread.open()
        assert (await main.next_outbound("imessage")).payload == "another reply"
        assert await main.next_outbound("web") is None

    asyncio.run(check())


async def bind_fixture(main):
    await main.bind_session((await main.checkpoint())["operation_id"], "root")
    stub_admission(main)


def stub_admission(main):
    enqueue = main.enqueue

    async def fake_status(session):
        return budget_snapshot(session=session)

    async def admit(event, *, observe=fake_status):
        return await enqueue(event, observe=observe)

    main.enqueue = admit


TEST_BUDGET = {
    "request_limit": 2**63 - 1,
    "token_limit": 5_000_000,
    "provider_turn_limit": 2**63 - 1,
}
TEST_WINDOW = {"kind": "utc_day", "warning_percents": [70, 90]}


def budget_snapshot(tokens=0, *, session="root", day="2026-01-01"):
    limits = {
        "requests": TEST_BUDGET["request_limit"],
        "tokens": TEST_BUDGET["token_limit"],
        "provider_turns": TEST_BUDGET["provider_turn_limit"],
    }
    used = {"requests": bool(tokens) * 1, "tokens": tokens, "provider_turns": 0}
    percent = tokens * 100 // limits["tokens"]
    return {
        **TEST_WINDOW,
        "limits": limits,
        "root_session_id": session,
        "window_id": day,
        "starts_at": f"{day}T00:00:00Z",
        "ends_at": f"{date.fromisoformat(day) + timedelta(days=1)}T00:00:00Z",
        "used": used,
        "remaining": {k: max(0, n - used[k]) for k, n in limits.items()},
        "state": "exhausted"
        if percent >= 100
        else "warning"
        if percent >= 70
        else "active",
        "exhausted": ["tokens"] if percent >= 100 else [],
        "in_flight": 0,
        "updated_at": f"{day}T00:00:00.000000Z",
        "next_warning_percent": next((p for p in (70, 90) if p > percent), None),
    }


def inbound(id, *, stamp=0, channel="web", route="owner"):
    return ChannelEvent(
        channel=channel,
        external_thread=route,
        external_message_id=str(id),
        text=f"input {id}",
        sent_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=stamp),
        presentation=Presentation(format="markdown", verbosity="normal"),
    )


def test_fifo_and_atomic_projection_rollback():
    async def check():
        main = await MainThread.open()
        await bind_fixture(main)
        newer = await main.enqueue(inbound("later", stamp=2))
        first = await main.enqueue(inbound("first", stamp=1))
        second = await main.enqueue(inbound("tied", stamp=1))
        claims = await asyncio.gather(*(main.claim_next() for _ in range(12)))
        assert {claim.id for claim in claims} == {first.id}
        assert await main.cancel(second.id, channel="web", expect="queued")
        await main.transition(first.id, "running")
        turn = ReplayTurn(
            "turn", "completed", first.delivery_id, (("reply", "answer"),)
        )
        with closing(connect("agent")) as db:
            db.execute(
                "CREATE TRIGGER stop_projection BEFORE INSERT ON main_thread_terminals BEGIN SELECT raise(ABORT, 'stop'); END"
            )
        with pytest.raises(sqlite3.IntegrityError, match="stop"):
            await main.project("root", None, [turn], "terminal")
        assert (await main.checkpoint())["cursor"] is None
        assert not rows("SELECT * FROM messages")
        assert not rows("SELECT * FROM message_text")
        assert (await main.active()).state == "running"
        with closing(connect("agent")) as db:
            db.execute("DROP TRIGGER stop_projection")
        await main.project("root", None, [turn], "terminal")
        assert (await main.checkpoint())["cursor"] == "terminal"
        assert rows(
            "SELECT text FROM message_text WHERE message_text MATCH 'answer'"
        ) == [{"text": "answer"}]
        with pytest.raises(ThreadInvariant):
            await main.transition(first.id, "failed", "changed terminal")
        assert await main.enqueue(replace(inbound("first"), text="duplicate")) == first
        assert (await main.claim_next()).id == newer.id

    asyncio.run(check())


def test_status_identity_migration_preserves_existing_block():
    async def check():
        main = await MainThread.open()
        await main.block("zeta_protocol")
        before = await main.checkpoint()
        # Recreate the previous schema shape, with an existing durable block.
        with closing(connect("agent")) as db:
            db.execute("ALTER TABLE main_thread_runner DROP COLUMN status_id")
        main = await MainThread.open()
        migrated = await main.checkpoint()
        assert {key: migrated[key] for key in before if key != "status_id"} == {
            key: value for key, value in before.items() if key != "status_id"
        }
        assert migrated["status_id"]
        main = await MainThread.open()
        await main.block("zeta_protocol")
        assert await main.checkpoint() == migrated
        await main.ready()
        ready = await main.checkpoint()
        assert ready["block"] is None and ready["status_id"] != migrated["status_id"]
        await main.ready()
        assert await main.checkpoint() == ready

    asyncio.run(check())


def test_atomic_admission_receipts_and_event_warnings(monkeypatch):
    async def check():
        main = await MainThread.open()
        events = [inbound(i) for i in range(201)]
        receipts = await asyncio.gather(*(main.enqueue(event) for event in events))
        assert sum(r.state == "accepted" for r in receipts) == 200
        assert sum(r.reason == "daily_event_limit" for r in receipts) == 1
        assert len(rows("SELECT * FROM main_thread_receipts")) == 201
        assert rows("SELECT accepted_events FROM main_thread_daily_admission") == [
            {"accepted_events": 200}
        ]
        assert [(w["metric"], w["percent"]) for w in await main.warnings()] == [
            ("events", 70),
            ("events", 90),
        ]
        assert not rows("SELECT * FROM daily_usage")
        monkeypatch.setattr(
            "nm_svc_agent.main_thread.now", lambda: "2040-01-01T00:00:00Z"
        )
        assert (
            await asyncio.gather(
                *(main.enqueue(replace(event, text="changed")) for event in events)
            )
            == receipts
        )
        assert rows("SELECT accepted_events FROM main_thread_daily_admission") == [
            {"accepted_events": 200}
        ]

    asyncio.run(check())


def test_admission_transaction_error_is_not_a_refusal():
    async def check():
        main = await MainThread.open()
        item = inbound("retry")
        with closing(connect("agent")) as db:
            db.execute("""CREATE TRIGGER fail_receipt BEFORE INSERT ON main_thread_receipts
                BEGIN SELECT RAISE(ABORT, 'fixture'); END""")
            with pytest.raises(sqlite3.IntegrityError):
                await main.enqueue(item)
            assert not rows("SELECT * FROM main_thread_events")
            assert not rows("SELECT * FROM main_thread_daily_admission")
            db.execute("DROP TRIGGER fail_receipt")
        assert (await main.enqueue(item)).state == "accepted"

    asyncio.run(check())


def test_stop_scope_queue_read_and_web_stop_notice():
    """Q5: web stops any event; iMessage only its own thread's events."""

    async def check():
        main = await MainThread.open()
        await bind_fixture(main)
        text = await main.enqueue(inbound("text", channel="imessage"))
        web = await main.enqueue(inbound("web", stamp=1))
        other = await main.enqueue(
            inbound("other", stamp=2, channel="imessage", route="other")
        )
        queued = await main.enqueue(inbound("queued", stamp=3, channel="imessage"))
        for event in (web, other):
            for expect in ("queued", "running"):
                assert not await main.cancel(
                    event.id, channel="imessage", external_thread="owner", expect=expect
                ), "iMessage cannot stop web work or another thread"
        with pytest.raises(StopRefused) as refused:
            await main.cancel(text.id, channel="web", expect="running")
        assert refused.value.code == "not_running"
        assert await main.cancel(queued.id, channel="web", expect="queued")
        assert await main.ended(queued.id) == {
            "event_id": queued.id,
            "channel": "imessage",
            "reason": "cancelled_before_send",
            "requested_by": "web",
        }
        assert (await main.claim_next()).id == text.id
        with pytest.raises(StopRefused) as refused:
            await main.cancel(text.id, channel="web", expect="queued")
        assert refused.value.code == "not_queued"
        assert await main.cancel(
            text.id, channel="imessage", external_thread="owner", expect="running"
        )
        snapshot = await main.queue()
        assert snapshot["active"] == {
            "event_id": text.id,
            "channel": "imessage",
            "state": "dispatching",
            "position": None,
            "preview": "input text",
            "sent_at": "2026-01-01T00:00:00.000000+00:00",
            "abort_requested": True,
            "tapback": False,
        }
        assert [(i["event_id"], i["position"]) for i in snapshot["queue"]] == [
            (web.id, 1),
            (other.id, 2),
        ]
        assert not snapshot["queue"][0]["abort_requested"]
        # A web request upgrades the requester; iMessage cannot downgrade it.
        assert await main.cancel(text.id, channel="web", expect="running")
        assert await main.cancel(
            text.id, channel="imessage", external_thread="owner", expect="running"
        )
        assert rows("SELECT requested_by FROM main_thread_aborts") == [
            {"requested_by": "web"}
        ]
        await main.transition(text.id, "running")
        turn = ReplayTurn("t1", "user_stop", text.delivery_id, (("r", "partial"),))
        await main.project("root", None, [turn], "t1")
        # A repeated projection after the abort row is gone adds nothing.
        await main.project("root", "t1", [turn], "t1")
        assert rows(
            "SELECT event_id,channel,payload FROM main_thread_outbound ORDER BY seq"
        ) == [
            {"event_id": text.id, "channel": "imessage", "payload": "stopped from web"}
        ]
        assert rows("SELECT text FROM messages WHERE role='assistant'") == [
            {"text": "partial"}
        ]
        assert (await main.ended(text.id))["requested_by"] == "web"
        assert not rows("SELECT * FROM main_thread_aborts")
        assert (await main.queue())["active"] is None

    asyncio.run(asyncio.wait_for(check(), 10))


def test_joined_texts_are_one_turn_through_stop_restart_and_replay():
    """A7: a held text claimed with the texts queued behind it is one turn: one
    delivery and reply, each text its own message and receipt, one stop for all,
    and a restart resumes the same joined set."""

    async def check():
        main = await MainThread.open()
        await bind_fixture(main)
        head = await main.enqueue(inbound("head", channel="imessage"))
        follow = await main.enqueue(inbound("follow", stamp=1, channel="imessage"))
        web = await main.enqueue(inbound("web", stamp=2))
        later = await main.enqueue(inbound("later", stamp=3, channel="imessage"))
        assert await main.will_join(follow.id) is True  # a web event ends it
        assert await main.will_join(web.id) is False
        assert await main.will_join(later.id) is False
        claimed = await main.claim_next()
        assert [event for event, _ in claimed.joined] == [follow.id]
        assert claimed.delivery_id == head.delivery_id
        assert claimed.text.splitlines() == [
            "[2026-01-01T00:00:00.000000+00:00] input head",
            "[2026-01-01T00:00:01.000000+00:00] input follow",
        ]
        queue = await main.queue()
        assert queue["active"]["event_id"] == head.id
        assert [item["event_id"] for item in queue["queue"]] == [web.id, later.id]

        # A restart reads the same turn; a second claim joins nothing new.
        main = await MainThread.open()
        assert await main.active() == claimed
        assert await main.claim_next() == claimed
        # A joined text cannot be cancelled alone; stopping it stops the turn.
        with pytest.raises(StopRefused):
            await main.cancel(
                follow.id, channel="imessage", external_thread="owner", expect="queued"
            )
        await main.transition(head.id, "running")
        assert await main.cancel(
            follow.id, channel="imessage", external_thread="owner", expect="running"
        )
        assert await main.abort_requested(head.id)
        turn = ReplayTurn("t1", "user_stop", head.delivery_id, (("r", "partial"),))
        await main.project("root", None, [turn], "c1")
        for event in (head, follow):
            assert await main.ended(event.id) == {
                "event_id": event.id,
                "channel": "imessage",
                "reason": "user_stop",
                "requested_by": "imessage",
            }
        assert rows("SELECT role,text FROM messages ORDER BY rowid")[:2] == [
            {"role": "user", "text": "input head"},
            {"role": "user", "text": "input follow"},
        ]
        assert [r["event_id"] for r in rows("SELECT * FROM main_thread_outbound")] == [
            head.id
        ]
        # Each text keeps its receipt.
        assert await main.enqueue(inbound("follow", stamp=1, channel="imessage")) == (
            follow
        )
        # The next claim is the web event alone: it was never joined.
        assert (await main.claim_next()).joined == ()

    asyncio.run(asyncio.wait_for(check(), 10))


def test_joined_texts_complete_with_one_reply_and_other_chat_never_joins():
    async def check():
        main = await MainThread.open()
        await bind_fixture(main)
        head = await main.enqueue(inbound("head", channel="imessage"))
        await main.enqueue(inbound("follow", stamp=1, channel="imessage"))
        other = await main.enqueue(
            inbound("other", stamp=2, channel="imessage", route="other")
        )
        await main.claim_next()
        await main.transition(head.id, "running")
        await main.add_message("answer", None, [])  # the turn's message() call
        turn = ReplayTurn("t1", "completed", head.delivery_id, (("r", "answer"),))
        await main.project("root", None, [turn], "c1")
        assert rows("SELECT state FROM main_thread_events ORDER BY seq") == [
            {"state": "completed"},
            {"state": "completed"},
            {"state": "queued"},  # another chat is never joined
        ]
        assert not rows("SELECT * FROM main_thread_outbound")
        texted = rows("SELECT event_id,text FROM main_thread_messages")
        assert texted == [{"event_id": head.id, "text": "answer"}]
        # A text from another chat behind the head is not joined.
        later = await main.enqueue(inbound("later", stamp=3, channel="imessage"))
        assert (await main.claim_next()).joined == ()
        assert (await main.queue())["queue"][0]["event_id"] == later.id
        assert (await main.active()).id == other.id

    asyncio.run(asyncio.wait_for(check(), 10))


def test_claim_joins_consecutive_imessage_texts_without_hold():
    """NM-283 S1: claim_next unconditionally joins consecutive queued same-chat
    non-tapback iMessage texts and stops at web, host, other-chat, or tapback
    boundaries."""

    async def check():
        main = await MainThread.open()
        await bind_fixture(main)
        head = await main.enqueue(inbound("first", stamp=0, channel="imessage"))
        second = await main.enqueue(inbound("second", stamp=3, channel="imessage"))
        third = await main.enqueue(inbound("third", stamp=6, channel="imessage"))
        web = await main.enqueue(inbound("web", stamp=7, channel="web"))
        other = await main.enqueue(
            inbound("other", stamp=8, channel="imessage", route="other-chat")
        )
        other2 = await main.enqueue(
            inbound("other2", stamp=9, channel="imessage", route="other-chat")
        )
        tap = await main.enqueue(
            inbound("tapback-1", stamp=10, channel="imessage", route="other-chat")
        )
        after_tap = await main.enqueue(
            inbound("after-tap", stamp=11, channel="imessage", route="other-chat")
        )
        host = await main.enqueue_host_event("watcher", {"ok": True}, "watch:1")
        # Order host right after after_tap by moving its sent_at, or verify host
        # boundary directly in a clean run below.
        assert host.state == "accepted"

        claimed = await main.claim_next()
        assert claimed.id == head.id
        stamps = {
            r["id"]: r["sent_at"]
            for r in rows("SELECT id, sent_at FROM main_thread_events")
        }
        assert claimed.joined == (
            (second.id, stamps[second.id]),
            (third.id, stamps[third.id]),
        )
        assert claimed.text.splitlines() == [
            f"[{stamps[head.id]}] input first",
            f"[{stamps[second.id]}] input second",
            f"[{stamps[third.id]}] input third",
        ]
        assert rows(
            "SELECT event_id, head_id FROM main_thread_joins ORDER BY rowid"
        ) == [
            {"event_id": second.id, "head_id": head.id},
            {"event_id": third.id, "head_id": head.id},
        ]
        states = {
            r["id"]: r["state"]
            for r in rows("SELECT id, state FROM main_thread_events")
        }
        assert states[head.id] == "dispatching"
        assert states[second.id] == "joined"
        assert states[third.id] == "joined"
        for queued_event in (web, other, other2, tap, after_tap, host):
            assert states[queued_event.id] == "queued"

        await main.transition(head.id, "running")
        await main.transition(head.id, "completed", "completed")

        # Web event never joins anything behind it.
        web_claim = await main.claim_next()
        assert web_claim.id == web.id and web_claim.joined == ()
        await main.transition(web.id, "running")
        await main.transition(web.id, "completed", "completed")

        # Same-chat run on other-chat joins other2, stops at tapback.
        other_claim = await main.claim_next()
        assert other_claim.id == other.id
        assert other_claim.joined == ((other2.id, stamps[other2.id]),)
        await main.transition(other.id, "running")
        await main.transition(other.id, "completed", "completed")

        # Tapback head never joins texts behind it.
        tap_claim = await main.claim_next()
        assert tap_claim.id == tap.id and tap_claim.joined == ()
        await main.transition(tap.id, "running")
        await main.transition(tap.id, "completed", "completed")

        # Text before host event stops at host boundary.
        later = await main.enqueue(
            replace(
                inbound("after-host", channel="imessage", route="other-chat"),
                sent_at=datetime.now(UTC) + timedelta(seconds=5),
            )
        )
        before_host = await main.claim_next()
        assert before_host.id == after_tap.id and before_host.joined == ()
        await main.transition(after_tap.id, "running")
        await main.transition(after_tap.id, "completed", "completed")

        # Host head never joins text behind it.
        host_claim = await main.claim_next()
        assert host_claim.id == host.id and host_claim.joined == ()
        await main.transition(host.id, "running")
        await main.transition(host.id, "completed", "completed")

        last_claim = await main.claim_next()
        assert last_claim.id == later.id and last_claim.joined == ()

        assert not hasattr(main, "join_run")

    asyncio.run(asyncio.wait_for(check(), 10))


def test_will_join_is_read_only_and_matches_claim_boundaries():
    """NM-283 S1: will_join is read-only and matches claim_next boundaries,
    existing joins, and active-head separation."""

    async def check():
        main = await MainThread.open()
        await bind_fixture(main)
        head = await main.enqueue(inbound("h", stamp=0, channel="imessage"))
        f1 = await main.enqueue(inbound("f1", stamp=3, channel="imessage"))
        f2 = await main.enqueue(inbound("f2", stamp=6, channel="imessage"))
        other = await main.enqueue(
            inbound("other", stamp=7, channel="imessage", route="other-chat")
        )
        after_other = await main.enqueue(
            inbound("after-other", stamp=8, channel="imessage")
        )

        before_events = rows("SELECT id, state FROM main_thread_events ORDER BY seq")
        before_joins = rows("SELECT event_id, head_id FROM main_thread_joins")

        assert await main.will_join(head.id) is False
        assert await main.will_join(f1.id) is True
        assert await main.will_join(f2.id) is True
        assert await main.will_join(other.id) is False
        assert await main.will_join(after_other.id) is False
        assert await main.will_join("unknown-event-id") is False

        # Strictly read-only: no claim, join, or mutation.
        assert rows("SELECT id, state FROM main_thread_events ORDER BY seq") == (
            before_events
        )
        assert rows("SELECT event_id, head_id FROM main_thread_joins") == before_joins

        # Once claimed, joined events still report True, while queued events
        # behind the active head report False (even same-chat behind another
        # queued event).
        claimed = await main.claim_next()
        assert claimed.id == head.id
        other_follow = await main.enqueue(
            inbound("other-follow", stamp=9, channel="imessage", route="other-chat")
        )
        assert await main.will_join(f1.id) is True
        assert await main.will_join(f2.id) is True
        assert await main.will_join(head.id) is False
        assert await main.will_join(other.id) is False
        assert await main.will_join(other_follow.id) is False
        assert await main.will_join(after_other.id) is False

        # Remains True while running and after completion.
        await main.transition(head.id, "running")
        assert await main.will_join(f1.id) is True
        assert await main.will_join(other.id) is False
        await main.transition(head.id, "completed", "completed")
        assert await main.will_join(f1.id) is True

        # With active cleared, other-chat head is followed by after_other (different chat)
        # so after_other does not join, and other_follow is after that boundary.
        assert await main.will_join(other.id) is False
        assert await main.will_join(after_other.id) is False
        assert await main.will_join(other_follow.id) is False

        # Tapback boundary and tapback head never join.
        await main.cancel(
            other.id, channel="imessage", external_thread="other-chat", expect="queued"
        )
        await main.cancel(
            other_follow.id,
            channel="imessage",
            external_thread="other-chat",
            expect="queued",
        )
        tap = await main.enqueue(inbound("tapback-9", stamp=10, channel="imessage"))
        behind_tap = await main.enqueue(
            inbound("behind-tap", stamp=11, channel="imessage")
        )
        assert await main.will_join(after_other.id) is False
        assert await main.will_join(tap.id) is False
        assert await main.will_join(behind_tap.id) is False
        assert await main.will_join(other.id) is False  # cancelled / non-queued

        # Web head never joins iMessage follow-up.
        await main.cancel(
            after_other.id, channel="imessage", external_thread="owner", expect="queued"
        )
        await main.cancel(
            tap.id, channel="imessage", external_thread="owner", expect="queued"
        )
        await main.cancel(
            behind_tap.id, channel="imessage", external_thread="owner", expect="queued"
        )
        web = await main.enqueue(inbound("web-head", stamp=12, channel="web"))
        behind_web = await main.enqueue(
            inbound("behind-web", stamp=13, channel="imessage")
        )
        assert await main.will_join(web.id) is False
        assert await main.will_join(behind_web.id) is False

    asyncio.run(asyncio.wait_for(check(), 10))


# NM-283 S2: dormant durable schemas, narrow helpers, and architecture gate


def test_nm283_s2_dormant_schemas_and_constraints():
    async def check():
        main = await MainThread.open()
        await bind_fixture(main)

        def columns(table):
            return [r["name"] for r in rows(f"PRAGMA table_info({table})")]

        assert columns("main_thread_steers") == [
            "event_id",
            "head_id",
            "delivery_id",
            "state",
            "outcome",
            "reason",
            "created_at",
            "settled_at",
            "projected_at",
        ]
        assert columns("main_thread_message_holds") == ["message_id", "head_id"]
        assert columns("main_thread_reply_releases") == [
            "id",
            "head_id",
            "reply_to",
            "released_at",
            "outcome",
            "acknowledged_at",
        ]

        head = await main.enqueue(inbound("s2-head", stamp=0, channel="imessage"))
        follow = await main.enqueue(inbound("s2-follow", stamp=1, channel="imessage"))
        follow2 = await main.enqueue(inbound("s2-follow2", stamp=2, channel="imessage"))

        # CHECK constraints on main_thread_steers.state and .outcome.
        with (
            closing(connect("agent")) as db,
            pytest.raises(sqlite3.IntegrityError),
            transaction(db, write=True),
        ):
            db.execute(
                """INSERT INTO main_thread_steers
                (event_id,head_id,delivery_id,state,outcome,reason,created_at)
                VALUES (?,?,?,'bogus',NULL,NULL,'2026-01-01T00:00:00Z')""",
                (follow.id, head.id, "steer-bad-state"),
            )
        with (
            closing(connect("agent")) as db,
            pytest.raises(sqlite3.IntegrityError),
            transaction(db, write=True),
        ):
            db.execute(
                """INSERT INTO main_thread_steers
                (event_id,head_id,delivery_id,state,outcome,reason,created_at)
                VALUES (?,?,?,'cancelled','unknown',NULL,'2026-01-01T00:00:00Z')""",
                (follow.id, head.id, "steer-bad-outcome"),
            )

        # Valid cancelled settlement with NULL outcome + UNIQUE delivery_id.
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute(
                """INSERT INTO main_thread_steers
                (event_id,head_id,delivery_id,state,outcome,reason,created_at,settled_at)
                VALUES (?,?,?,'cancelled',NULL,'unknown','2026-01-01T00:00:00Z','2026-01-01T00:00:01Z')""",
                (follow.id, head.id, "steer-unique-id"),
            )
        with (
            closing(connect("agent")) as db,
            pytest.raises(sqlite3.IntegrityError),
            transaction(db, write=True),
        ):
            db.execute(
                """INSERT INTO main_thread_steers
                (event_id,head_id,delivery_id,state,outcome,reason,created_at)
                VALUES (?,?,?,'reserved',NULL,NULL,'2026-01-01T00:00:00Z')""",
                (follow2.id, head.id, "steer-unique-id"),
            )

        # CHECK constraint on main_thread_reply_releases.outcome and UNIQUE head_id.
        with (
            closing(connect("agent")) as db,
            pytest.raises(sqlite3.IntegrityError),
            transaction(db, write=True),
        ):
            db.execute(
                """INSERT INTO main_thread_reply_releases
                (id,head_id,reply_to,released_at,outcome,acknowledged_at)
                VALUES (?,?,NULL,'2026-01-01T00:00:00Z','invalid',NULL)""",
                ("rel-bad", head.id),
            )
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute(
                """INSERT INTO main_thread_reply_releases
                (id,head_id,reply_to,released_at,outcome,acknowledged_at)
                VALUES (?,?,NULL,'2026-01-01T00:00:00Z',NULL,NULL)""",
                ("rel-1", head.id),
            )
        with (
            closing(connect("agent")) as db,
            pytest.raises(sqlite3.IntegrityError),
            transaction(db, write=True),
        ):
            db.execute(
                """INSERT INTO main_thread_reply_releases
                (id,head_id,reply_to,released_at,outcome,acknowledged_at)
                VALUES (?,?,NULL,'2026-01-01T00:00:00Z',NULL,NULL)""",
                ("rel-2", head.id),
            )

        # Additive rollback compatibility: legacy DB reopen + re-open succeeds cleanly.
        LegacyDatabase.initialize()
        assert (await MainThread.open()).conversation_id == main.conversation_id
        assert not rows("PRAGMA foreign_key_check")

    asyncio.run(asyncio.wait_for(check(), 10))


def test_nm283_s2_steer_reservation_and_fallback_without_stop():
    async def check():
        main = await MainThread.open()
        await bind_fixture(main)

        head = await main.enqueue(inbound("h", stamp=0, channel="imessage"))
        claimed = await main.claim_next()
        assert claimed.id == head.id
        await main.transition(head.id, "running")

        s1 = await main.enqueue(inbound("s1", stamp=1, channel="imessage"))
        s2 = await main.enqueue(inbound("s2", stamp=2, channel="imessage"))
        web = await main.enqueue(inbound("w", stamp=3, channel="web"))
        s3 = await main.enqueue(inbound("s3", stamp=4, channel="imessage"))

        r1 = await main.reserve_steer(head.id)
        assert r1 is not None
        assert r1.event_id == s1.id
        assert r1.head_id == head.id
        assert r1.state == "reserved"
        assert r1.outcome is None
        assert r1.delivery_id != s1.delivery_id

        # Hidden from presentation queue() and dispatch_queue() while steering.
        q = await main.queue()
        assert [item["event_id"] for item in q["queue"]] == [s2.id, web.id, s3.id]
        assert [item["event_id"] for item in await main.dispatch_queue()] == [
            s2.id,
            web.id,
            s3.id,
        ]
        assert await main.will_join(s1.id) is False

        r2 = await main.reserve_steer(head.id)
        assert r2 is not None and r2.event_id == s2.id
        # Stops at the web boundary: s3 behind web is never reserved.
        assert await main.reserve_steer(head.id) is None

        # Accepted RPC moves reserved -> queued (idempotent).
        q1 = await main.mark_steer_queued(s1.id)
        assert q1.state == "queued"
        assert (await main.mark_steer_queued(s1.id)).state == "queued"

        # Without a durable stop on head, dropped and unknown return source to
        # queued with untouched event delivery_id and are never re-steered.
        d1 = await main.settle_steer_dropped(s1.id, status="dropped", reason="evicted")
        assert d1.state == "dropped" and d1.outcome == "dropped"
        assert d1.reason == "evicted" and d1.settled_at is not None
        d2 = await main.settle_steer_dropped(s2.id, status="unknown", reason="refused")
        assert d2.state == "dropped" and d2.outcome == "dropped"

        ev1 = rows(
            "SELECT state,delivery_id FROM main_thread_events WHERE id=?", (s1.id,)
        )[0]
        assert ev1 == {"state": "queued", "delivery_id": s1.delivery_id}
        assert (
            rows("SELECT * FROM main_thread_terminals WHERE event_id=?", (s1.id,)) == []
        )

        # Previously dropped source is not re-steered, and a new follow-up
        # cannot jump ahead of it.
        await main.enqueue(inbound("s4", stamp=5, channel="imessage"))
        assert await main.reserve_steer(head.id) is None

        # Ordinary claim joins s1 + s2 once head finishes (using s1's original delivery_id).
        await main.transition(head.id, "completed", "completed")
        fallback = await main.claim_next()
        assert fallback.id == s1.id
        assert fallback.delivery_id == s1.delivery_id
        assert [eid for eid, _ in fallback.joined] == [s2.id]
        # Steer mappings remain permanently retained.
        assert len(await main.steers_for_head(head.id)) == 2

    asyncio.run(asyncio.wait_for(check(), 10))


def test_nm283_s2_stop_logical_head_mapping_from_hidden_steering_and_all_steers():
    async def check():
        main = await MainThread.open()
        await bind_fixture(main)

        head = await main.enqueue(
            inbound("head", stamp=0, channel="imessage", route="chat-1")
        )
        await main.claim_next()
        await main.transition(head.id, "running")

        s1 = await main.enqueue(
            inbound("s1", stamp=1, channel="imessage", route="chat-1")
        )
        s2 = await main.enqueue(
            inbound("s2", stamp=2, channel="imessage", route="chat-1")
        )
        s3 = await main.enqueue(
            inbound("s3", stamp=3, channel="imessage", route="chat-1")
        )
        other_chat = await main.enqueue(
            inbound("other", stamp=4, channel="imessage", route="chat-2")
        )
        web_q = await main.enqueue(inbound("web-q", stamp=5, channel="web"))
        ord_q = await main.enqueue(
            inbound("ord-q", stamp=6, channel="imessage", route="chat-1")
        )

        # Reserve all three same-chat steers: s1 reserved (hidden), s2 queued (hidden),
        # s3 delivered (joined).
        assert (await main.reserve_steer(head.id)).event_id == s1.id
        assert (await main.reserve_steer(head.id)).event_id == s2.id
        assert (await main.reserve_steer(head.id)).event_id == s3.id
        await main.mark_steer_queued(s2.id)
        await main.settle_steer_delivered(s3.id)

        # queue() hides steering sources s1 and s2 and joined s3.
        q_ids = [item["event_id"] for item in (await main.queue())["queue"]]
        assert s1.id not in q_ids and s2.id not in q_ids and s3.id not in q_ids
        assert q_ids == [other_chat.id, web_q.id, ord_q.id]

        # Out-of-scope chat cannot stop via hidden steering source s1.
        assert (
            await main.request_stop(s1.id, channel="imessage", external_thread="chat-2")
            is None
        )
        assert not await main.abort_requested(head.id)

        # Stopping via hidden steering source s1 maps to head and returns ALL steers.
        stop = await main.request_stop(
            s1.id, channel="imessage", external_thread="chat-1"
        )
        assert stop is not None
        assert stop.head_id == head.id
        assert stop.requested_by == "imessage"
        assert [s.event_id for s in stop.steers] == [s1.id, s2.id, s3.id]
        assert await main.abort_requested(head.id) is True

        # No new steer may be reserved once stop is requested on the head.
        assert await main.reserve_steer(head.id) is None

        # Web stop via another hidden steering source upgrades requester to 'web'.
        web_stop = await main.request_stop(s2.id, channel="web")
        assert web_stop is not None
        assert web_stop.head_id == head.id
        assert web_stop.requested_by == "web"
        assert [s.event_id for s in web_stop.steers] == [s1.id, s2.id, s3.id]

        # iMessage stop via joined source s3 never downgrades 'web'.
        joined_stop = await main.request_stop(
            s3.id, channel="imessage", external_thread="chat-1"
        )
        assert joined_stop.requested_by == "web"

        # Atomic chat stop cancels ordinary queued events in chat-1 only and
        # returns the stopped logical head with all its steers.
        chat_stop = await main.stop_chat("chat-1")
        assert chat_stop.cancelled_queued == (ord_q.id,)
        assert len(chat_stop.stopped_heads) == 1
        assert chat_stop.stopped_heads[0].head_id == head.id
        assert chat_stop.stopped_heads[0].requested_by == "web"
        assert [s.event_id for s in chat_stop.stopped_heads[0].steers] == [
            s1.id,
            s2.id,
            s3.id,
        ]
        assert (await main.ended(ord_q.id))["reason"] == "cancelled_before_send"
        # Other chat and web queued events stay untouched.
        assert [item["event_id"] for item in (await main.queue())["queue"]] == [
            other_chat.id,
            web_q.id,
        ]

    asyncio.run(asyncio.wait_for(check(), 10))


def test_nm283_s2_stopped_unknown_cancel_without_fallback_and_join_inheritance():
    async def check():
        main = await MainThread.open()
        await bind_fixture(main)

        head = await main.enqueue(
            inbound("h", stamp=0, channel="imessage", route="chat-1")
        )
        claim_joined = await main.enqueue(
            inbound("cj", stamp=1, channel="imessage", route="chat-1")
        )
        claimed = await main.claim_next()
        assert claimed.id == head.id
        assert [eid for eid, _ in claimed.joined] == [claim_joined.id]
        await main.transition(head.id, "running")

        s_del = await main.enqueue(
            inbound("s-del", stamp=2, channel="imessage", route="chat-1")
        )
        s_unk = await main.enqueue(
            inbound("s-unk", stamp=3, channel="imessage", route="chat-1")
        )
        s_race = await main.enqueue(
            inbound("s-race", stamp=4, channel="imessage", route="chat-1")
        )
        s_drp = await main.enqueue(
            inbound("s-drp", stamp=5, channel="imessage", route="chat-1")
        )
        s_awaiting_fb = await main.enqueue(
            inbound("s-fb", stamp=6, channel="imessage", route="chat-1")
        )

        # Drop s_awaiting_fb BEFORE stop so it sits queued awaiting fallback.
        for ev in (s_del, s_unk, s_race, s_drp, s_awaiting_fb):
            assert (await main.reserve_steer(head.id)).event_id == ev.id
        await main.settle_steer_dropped(s_awaiting_fb.id, status="dropped")
        await main.mark_steer_queued(s_del.id)
        await main.settle_steer_delivered(s_del.id)
        await main.mark_steer_queued(s_drp.id)

        # cancel_stopped_steer refuses when head has no stop request.
        with pytest.raises(ThreadInvariant, match="no stop request"):
            await main.cancel_stopped_steer(s_unk.id, status="unknown")

        # Request stop via iMessage first, cancel s_unk as unknown, then upgrade to web.
        await main.request_stop(s_unk.id, channel="imessage", external_thread="chat-1")

        # stop_chat must not cancel s_awaiting_fb with cancelled_before_send:
        # it stays owned by the stopped logical head for user_stop.
        chat_stop = await main.stop_chat("chat-1")
        assert chat_stop.cancelled_queued == ()
        assert rows(
            "SELECT state FROM main_thread_events WHERE id=?", (s_awaiting_fb.id,)
        ) == [{"state": "queued"}]

        # Stopped `unknown` cancels directly without fallback (outcome is NULL).
        c_unk = await main.cancel_stopped_steer(s_unk.id, status="unknown")
        assert c_unk.state == "cancelled"
        assert c_unk.outcome is None
        assert c_unk.reason == "unknown"
        assert c_unk.settled_at is not None
        assert rows("SELECT state FROM main_thread_events WHERE id=?", (s_unk.id,)) == [
            {"state": "cancelled"}
        ]
        # Idempotent repeat.
        assert (await main.cancel_stopped_steer(s_unk.id, status="unknown")).state == (
            "cancelled"
        )

        # Upgrade stop requester from imessage -> web before finishing reconciliation.
        await main.request_stop(s_race.id, channel="web")

        # Even settle_steer_dropped(status="unknown") never falls back to queued
        # once a durable stop exists on the mapped head.
        c_race = await main.settle_steer_dropped(s_race.id, status="unknown")
        assert c_race.state == "cancelled" and c_race.outcome is None
        assert rows(
            "SELECT state FROM main_thread_events WHERE id=?", (s_race.id,)
        ) == [{"state": "cancelled"}]

        # Delivered steer cannot be directly cancelled: it inherits via join.
        with pytest.raises(ThreadInvariant, match="inherits head terminal"):
            await main.cancel_stopped_steer(s_del.id, status="dropped")

        # Finalize refuses while queued/awaiting-fallback steers remain unreconciled.
        with pytest.raises(ThreadInvariant, match="unreconciled steer"):
            await main.finalize_stopped_head(head.id)

        c_drp = await main.cancel_stopped_steer(s_drp.id, status="dropped")
        assert c_drp.state == "cancelled" and c_drp.outcome == "dropped"

        with pytest.raises(ThreadInvariant, match="unreconciled dropped steer"):
            await main.finalize_stopped_head(head.id)

        c_fb = await main.cancel_stopped_steer(s_awaiting_fb.id, status="dropped")
        assert c_fb.state == "cancelled" and c_fb.outcome == "dropped"

        # Now finalize: head, claim-joined, and delivered-steer join all end as
        # cancelled/user_stop with requester 'web', and s_unk's requester syncs to 'web'.
        assert await main.finalize_stopped_head(head.id) is None
        assert not await main.abort_requested(head.id)
        for ev in (head, claim_joined, s_del, s_unk, s_race, s_drp, s_awaiting_fb):
            assert rows(
                "SELECT state FROM main_thread_events WHERE id=?", (ev.id,)
            ) == [{"state": "cancelled"}]
            ended = await main.ended(ev.id)
            assert ended["reason"] == "user_stop"
            assert ended["requested_by"] == "web"

        # Delivered steer row is retained; projection marks only delivered rows projected.
        projected = await main.mark_steers_projected(head.id)
        by_id = {s.event_id: s for s in projected}
        assert by_id[s_del.id].state == "projected"
        assert by_id[s_del.id].projected_at is not None
        for sid in (s_unk.id, s_race.id, s_drp.id, s_awaiting_fb.id):
            assert by_id[sid].state == "cancelled"
            assert by_id[sid].projected_at is None
        assert await main.claim_next() is None

    asyncio.run(asyncio.wait_for(check(), 10))


def test_nm283_s2_atomic_dropped_release_and_source_acknowledgement():
    async def check():
        main = await MainThread.open()
        await bind_fixture(main)

        # Earlier unheld message (existing path) must remain untouched.
        unheld_id = await main.add_message("legacy unheld", None, [])

        head = await main.enqueue(
            inbound("h-rel", stamp=0, channel="imessage", route="chat-1")
        )
        await main.claim_next()
        await main.transition(head.id, "running")

        media_1 = [
            {
                "artifact_id": "art-1",
                "name": "a.png",
                "mime": "image/png",
                "size": 123,
            }
        ]
        media_2 = [
            {
                "artifact_id": "art-2",
                "name": "b.pdf",
                "mime": "application/pdf",
                "size": 456,
            }
        ]
        m1 = await main.add_held_message("first held", head.id, media_1)
        m2 = await main.add_held_message("second held", None, media_2)
        await main.request_stop(head.id, channel="web")

        # Inject a failure during source media ack: entire stop+drop rolls back.
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute("""CREATE TRIGGER fail_media_ack
                          BEFORE UPDATE OF acknowledged_at ON main_thread_message_media
                          BEGIN SELECT raise(ABORT, 'injected media ack failure'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="injected media ack failure"):
            await main.finalize_stopped_head(head.id)
        assert rows("SELECT state FROM main_thread_events WHERE id=?", (head.id,)) == [
            {"state": "running"}
        ]
        assert await main.abort_requested(head.id) is True
        assert rows("SELECT * FROM main_thread_reply_releases") == []
        assert rows(
            "SELECT acknowledged_at FROM main_thread_messages WHERE id IN (?,?)",
            (m1, m2),
        ) == [{"acknowledged_at": None}, {"acknowledged_at": None}]
        assert rows(
            "SELECT acknowledged_at FROM main_thread_message_media WHERE message_id IN (?,?)",
            (m1, m2),
        ) == [{"acknowledged_at": None}, {"acknowledged_at": None}]

        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute("DROP TRIGGER fail_media_ack")

        # Atomic commit: head stopped, dropped release recorded, all held sources
        # and media acknowledged with the exact same timestamp.
        from nm_svc_agent.main_thread import release_id_for_head

        release = await main.finalize_stopped_head(head.id)
        assert release is not None
        assert release.id == release_id_for_head(head.id)
        assert release.head_id == head.id
        assert release.reply_to == "h-rel"
        assert release.outcome == "dropped"
        assert release.acknowledged_at is not None

        for row in rows(
            "SELECT acknowledged_at FROM main_thread_messages WHERE id IN (?,?)",
            (m1, m2),
        ):
            assert row["acknowledged_at"] == release.acknowledged_at
        for row in rows(
            "SELECT acknowledged_at FROM main_thread_message_media WHERE message_id IN (?,?)",
            (m1, m2),
        ):
            assert row["acknowledged_at"] == release.acknowledged_at

        # Pre-NM-283 _OUTBOX sees only the earlier unheld message, zero held rows.
        out = await main.next_outbound("imessage")
        assert out is not None and out.id == unheld_id
        assert await main.ack_outbound("imessage", unheld_id) is True
        assert await main.next_outbound("imessage") is None

        # Idempotent repeat of drop_held_release keeps the same timestamp.
        again = await main.drop_held_release(head.id)
        assert again == release

        # Also test ack_reply_release(outcome="sent") atomically acks all held
        # sources on a second head and rejects conflicting outcomes.
        head2 = await main.enqueue(
            inbound("h-sent", stamp=10, channel="imessage", route="chat-1")
        )
        await main.claim_next()
        await main.transition(head2.id, "running")
        m3 = await main.add_held_message("bundle text", None, media_1)
        rel2_id = release_id_for_head(head2.id)
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute(
                """INSERT INTO main_thread_reply_releases
                (id,head_id,reply_to,released_at,outcome,acknowledged_at)
                VALUES (?,?,NULL,'2026-01-01T00:00:10Z',NULL,NULL)""",
                (rel2_id, head2.id),
            )
        sent = await main.ack_reply_release(rel2_id, outcome="sent")
        assert sent is not None and sent.outcome == "sent" and sent.acknowledged_at
        assert rows(
            "SELECT acknowledged_at FROM main_thread_messages WHERE id=?", (m3,)
        ) == [{"acknowledged_at": sent.acknowledged_at}]
        assert rows(
            "SELECT acknowledged_at FROM main_thread_message_media WHERE message_id=?",
            (m3,),
        ) == [{"acknowledged_at": sent.acknowledged_at}]
        assert await main.next_outbound("imessage") is None
        with pytest.raises(ThreadInvariant, match="conflicting reply release outcome"):
            await main.ack_reply_release(rel2_id, outcome="dropped")

    asyncio.run(asyncio.wait_for(check(), 10))


def test_nm283_s3_composite_replay_in_turn_and_unread_successor_coalescing():
    """NM-283 S3: pure composite replay covers in-turn delivered steers,
    unread-steer successor chains (single & multi-hop), held-open predecessor
    and cursor invariants, deterministic step/reasoning ordinals, interrupted
    successors, unmapped steer wakes, and duplicate call rejection."""
    from nm_svc_agent import _main_replay
    from nm_svc_agent.main_thread import Steer
    from nm_svc_agent.steps import Call, Reasoning

    def make_steer(event_id, head_id, delivery_id, state="queued"):
        return Steer(
            event_id=event_id,
            head_id=head_id,
            delivery_id=delivery_id,
            state=state,
            outcome="delivered" if state in ("delivered", "projected") else None,
            reason=None,
            created_at="2026-01-01T00:00:00Z",
            settled_at="2026-01-01T00:00:01Z"
            if state in ("delivered", "projected")
            else None,
            projected_at="2026-01-01T00:00:02Z" if state == "projected" else None,
        )

    def steer_rows(delivery_id, text="follow-up", status="delivered"):
        content = [{"type": "text", "text": text}]
        end = {
            "id": f"st-{delivery_id}",
            "role": "system",
            "event": "delivery_status",
            "delivery_id": delivery_id,
            "method": "steer",
            "status": status,
            "content": content,
        }
        if status == "dropped":
            return [end | {"reason": "turn_end"}]
        return [
            {
                "id": f"in-{delivery_id}",
                "role": "user",
                "delivery_id": delivery_id,
                "content": content,
            },
            end,
        ]

    def assistant_row(
        row_id, *, thinking=None, text=None, call_id=None, tool_name="nm__message"
    ):
        parts = []
        if thinking:
            parts.append({"type": "thinking", "text": thinking})
        if text:
            parts.append({"type": "text", "text": text})
        if call_id:
            parts.append(
                {
                    "type": "tool_use",
                    "tool_call": {
                        "id": call_id,
                        "name": tool_name,
                        "arguments": {"text": text or "hi"},
                        "arguments_truncated": False,
                    },
                }
            )
        return {"id": row_id, "role": "assistant", "content": parts}

    def tool_res(row_id, call_id, content='{"ok":true}'):
        return {
            "id": row_id,
            "role": "tool",
            "tool_result": {
                "tool_call_id": call_id,
                "content": content,
                "is_error": False,
            },
        }

    def end_row(turn_id, reason="completed"):
        return {
            "id": f"end-{turn_id}",
            "role": "system",
            "event": "served_turn_end",
            "data": {"turn_id": turn_id, "reason": reason},
        }

    def start_row(turn_id):
        return {
            "id": f"start-{turn_id}",
            "role": "system",
            "event": "turn_start",
            "data": {"turn": 2, "turn_id": turn_id, "cause": None},
        }

    # Earlier completed turn before cursor.
    prior_rows = [
        {"id": "in-prev", "role": "user", "delivery_id": "del-prev", "content": []},
        assistant_row("r-prev", text="earlier"),
        end_row("t-prev"),
    ]

    # 1. Delivered-in-turn steer stays inside predecessor; predecessor owns turn.
    head_del = "del-head"
    s1 = make_steer("e-s1", "e-head", "steer-1", state="queued")
    in_turn_rows = [
        *prior_rows,
        {"id": "in-head", "role": "user", "delivery_id": head_del, "content": []},
        assistant_row("r-p1", thinking="pred thought", text="pred text", call_id="c-1"),
        tool_res("tr-1", "c-1"),
        *steer_rows("steer-1", "in-turn steer"),
        assistant_row("r-p2", thinking="after steer", text="after steer reply"),
        end_row("t-pred"),
    ]
    rep = _main_replay.completed_turns_composite(
        in_turn_rows, "end-t-prev", head_del, True, (s1,)
    )
    assert len(rep.turns) == 1
    assert rep.turns[0].turn.id == "t-pred"
    assert rep.turns[0].turn.delivery_id == head_del
    assert rep.turns[0].turn.terminal == "completed"
    assert rep.turns[0].turn.replies == (
        ("r-p1", "pred text"),
        ("r-p2", "after steer reply"),
    )
    assert rep.turns[0].delivered_steers == ("steer-1",)
    assert rep.next_cursor == "end-t-pred"
    assert rep.chain_open is False

    # 2. Predecessor ended with an unread queued steer s2 -> held open, cursor fixed.
    s2 = make_steer("e-s2", "e-head", "steer-2", state="queued")
    s3 = make_steer("e-s3", "e-head", "steer-3", state="queued")
    rep_held = _main_replay.completed_turns_composite(
        in_turn_rows, "end-t-prev", head_del, True, (s1, s2, s3)
    )
    assert rep_held.turns == ()
    assert rep_held.next_cursor == "end-t-prev"
    assert rep_held.predecessor_ended is True
    assert rep_held.chain_open is True
    assert rep_held.delivered_steers == ("steer-1",)

    # 3. Open successor continuation started by s2 & s3 (no terminal yet).
    open_succ_rows = [
        *in_turn_rows,
        start_row("t-succ-1"),
        *steer_rows("steer-2", "second"),
        *steer_rows("steer-3", "third"),
        assistant_row("r-s1", thinking="succ thought", text="succ partial"),
    ]
    rep_open = _main_replay.completed_turns_composite(
        open_succ_rows, "end-t-prev", head_del, False, (s1, s2, s3)
    )
    assert rep_open.turns == ()
    assert rep_open.next_cursor == "end-t-prev"
    assert rep_open.chain_open is True
    assert rep_open.tail_owner.continuation is True
    assert rep_open.tail_owner.delivery_id == head_del
    assert rep_open.tail_owner.owner_delivery_ids == ("steer-2", "steer-3")
    assert rep_open.tail_owner.delivered_steers == ("steer-1", "steer-2", "steer-3")

    # 4. Multi-hop successor chain (successor 1 ends, successor 2 starts without
    # turn_start and ends with terminal "error").
    s4 = make_steer("e-s4", "e-head", "steer-4", state="queued")
    multi_hop_rows = [
        *open_succ_rows,
        assistant_row("r-s1-call", call_id="c-2"),
        tool_res("tr-2", "c-2"),
        end_row("t-succ-1", reason="completed"),
        *steer_rows("steer-4", "fourth"),
        assistant_row("r-s2", thinking="hop2 thought", text="final reply"),
        end_row("t-succ-2", reason="error"),
    ]
    rep_multi = _main_replay.completed_turns_composite(
        multi_hop_rows, "end-t-prev", head_del, True, (s1, s2, s3, s4)
    )
    assert len(rep_multi.turns) == 1
    comp = rep_multi.turns[0]
    assert comp.turn.id == "t-pred"
    assert comp.turn.delivery_id == head_del
    assert comp.turn.terminal == "error"
    assert rep_multi.next_cursor == "end-t-succ-2"
    assert comp.successor_turn_ids == ("t-succ-1", "t-succ-2")
    assert comp.delivered_steers == ("steer-1", "steer-2", "steer-3", "steer-4")
    assert comp.turn.replies == (
        ("r-p1", "pred text"),
        ("r-p2", "after steer reply"),
        ("r-s1", "succ partial"),
        ("r-s2", "final reply"),
    )
    # Verify deterministic replies_before offsets and monotonic Reasoning ordinals.
    reasonings = [s for s in comp.turn.steps if isinstance(s, Reasoning)]
    calls = [s for s in comp.turn.steps if isinstance(s, Call)]
    assert [(r.replies_before, r.ordinal, r.text) for r in reasonings] == [
        (0, 0, "pred thought"),
        (1, 1, "after steer"),
        (2, 2, "succ thought"),
        (3, 3, "hop2 thought"),
    ]
    assert [(c.replies_before, c.call_id) for c in calls] == [
        (1, "c-1"),
        (3, "c-2"),
    ]

    # 5. Interrupted successor followed by a wake: composite ends "interrupted",
    # wake remains its own separate turn after it.
    interrupted_rows = [
        *open_succ_rows,
        start_row("w-after"),
        assistant_row("r-wake", text="wake text"),
        end_row("w-after", reason="completed"),
    ]
    rep_int = _main_replay.completed_turns_composite(
        interrupted_rows, "end-t-prev", head_del, True, (s1, s2, s3)
    )
    assert len(rep_int.turns) == 2
    assert rep_int.turns[0].turn.delivery_id == head_del
    assert rep_int.turns[0].turn.terminal == "interrupted"
    assert rep_int.turns[0].turn.replies == (
        ("r-p1", "pred text"),
        ("r-p2", "after steer reply"),
        ("r-s1", "succ partial"),
    )
    assert rep_int.turns[1].turn.delivery_id is None
    assert rep_int.turns[1].turn.id == "w-after"
    assert rep_int.next_cursor == "end-w-after"

    # 6. Unmapped steer successor (no matching steer in mapping) stays a wake.
    unmapped_rows = [
        *in_turn_rows,
        *steer_rows("steer-unmapped", "stray"),
        assistant_row("r-stray", text="stray reply"),
        end_row("t-stray"),
    ]
    rep_unmapped = _main_replay.completed_turns_composite(
        unmapped_rows, "end-t-prev", head_del, True, (s1,)
    )
    assert len(rep_unmapped.turns) == 2
    assert rep_unmapped.turns[0].turn.delivery_id == head_del
    assert rep_unmapped.turns[1].turn.delivery_id is None
    assert rep_unmapped.turns[1].turn.id == "t-stray"

    # 7. Duplicate tool call ID across predecessor and successor fails closed.
    dup_call_rows = [
        *in_turn_rows,
        *steer_rows("steer-2", "dup"),
        assistant_row("r-dup", call_id="c-1"),
        tool_res("tr-dup", "c-1"),
        end_row("t-dup"),
    ]
    with pytest.raises(ThreadInvariant, match="duplicate history tool call"):
        _main_replay.completed_turns_composite(
            dup_call_rows, "end-t-prev", head_del, True, (s1, s2)
        )


def test_nm283_s3_deterministic_composite_projection_across_restart():
    """NM-283 S3: composite projection writes head + joined inputs once, keeps
    per-call message() transcript placement, creates one deterministic release,
    marks delivered steers projected, and is byte-identical across restart."""
    import json

    from nm_svc_agent import _main_replay
    from nm_svc_agent.main_thread import release_id_for_head
    from nm_svc_agent.steps import reasoning_id

    async def check():
        main = await MainThread.open()
        await bind_fixture(main)

        head = await main.enqueue(
            inbound("h-comp", stamp=0, channel="imessage", route="chat-1")
        )
        claimed = await main.claim_next()
        await main.transition(head.id, "running")
        s1 = await main.enqueue(
            inbound("s-comp", stamp=2, channel="imessage", route="chat-1")
        )
        steer = await main.reserve_steer(head.id)
        await main.mark_steer_queued(s1.id)

        m1 = await main.add_held_message(
            "part one",
            head.id,
            [
                {
                    "artifact_id": "art-1",
                    "name": "a.png",
                    "mime": "image/png",
                    "size": 10,
                }
            ],
        )
        m2 = await main.add_held_message(
            "part two",
            None,
            [
                {
                    "artifact_id": "art-2",
                    "name": "b.pdf",
                    "mime": "application/pdf",
                    "size": 20,
                }
            ],
        )

        # Build full history: predecessor calls m1, unread steer starts successor calling m2.
        hist = [
            {
                "id": "in-h",
                "role": "user",
                "delivery_id": claimed.delivery_id,
                "content": [],
            },
            {
                "id": "r-1",
                "role": "assistant",
                "content": [
                    {"type": "thinking", "text": "pred plan"},
                    {"type": "text", "text": "working on part one"},
                    {
                        "type": "tool_use",
                        "tool_call": {
                            "id": "call-m1",
                            "name": "nm__message",
                            "arguments": {"text": "part one"},
                            "arguments_truncated": False,
                        },
                    },
                ],
            },
            {
                "id": "tr-1",
                "role": "tool",
                "tool_result": {
                    "tool_call_id": "call-m1",
                    "content": json.dumps({"ok": True, "receipt": {"id": m1}}),
                    "is_error": False,
                },
            },
            {
                "id": "end-t1",
                "role": "system",
                "event": "served_turn_end",
                "data": {"turn_id": "t1", "reason": "completed"},
            },
            {
                "id": "start-t2",
                "role": "system",
                "event": "turn_start",
                "data": {"turn": 2, "turn_id": "t2", "cause": None},
            },
            {
                "id": "in-s1",
                "role": "user",
                "delivery_id": steer.delivery_id,
                "content": [{"type": "text", "text": "s-comp"}],
            },
            {
                "id": "st-s1",
                "role": "system",
                "event": "delivery_status",
                "delivery_id": steer.delivery_id,
                "method": "steer",
                "status": "delivered",
                "content": [{"type": "text", "text": "s-comp"}],
            },
            {
                "id": "r-2",
                "role": "assistant",
                "content": [
                    {"type": "thinking", "text": "succ plan"},
                    {"type": "text", "text": "working on part two"},
                    {
                        "type": "tool_use",
                        "tool_call": {
                            "id": "call-m2",
                            "name": "nm__message",
                            "arguments": {"text": "part two"},
                            "arguments_truncated": False,
                        },
                    },
                ],
            },
            {
                "id": "tr-2",
                "role": "tool",
                "tool_result": {
                    "tool_call_id": "call-m2",
                    "content": json.dumps({"ok": True, "receipt": {"id": m2}}),
                    "is_error": False,
                },
            },
            {
                "id": "end-t2",
                "role": "system",
                "event": "served_turn_end",
                "data": {"turn_id": "t2", "reason": "completed"},
            },
        ]

        # Before successor terminal, no release and no release-aware outbox item.
        pre_rep = _main_replay.completed_turns_composite(
            hist[:-1],
            None,
            claimed.delivery_id,
            False,
            await main.steers_for_head(head.id),
        )
        assert pre_rep.turns == ()
        assert await main.next_outbound_with_releases("imessage") is None
        assert rows("SELECT * FROM main_thread_reply_releases") == []

        # Settle delivered steer -> joined, then project_composite.
        await main.settle_steer_delivered(s1.id)
        rep = _main_replay.completed_turns_composite(
            hist, None, claimed.delivery_id, True, await main.steers_for_head(head.id)
        )
        assert len(rep.turns) == 1
        await main.project_composite("root", None, [rep.turns[0].turn], rep.next_cursor)

        snapshot_messages = rows(
            "SELECT id,role,text,delivery_id,state FROM messages ORDER BY rowid"
        )
        snapshot_releases = rows("SELECT * FROM main_thread_reply_releases")
        assert len(snapshot_releases) == 1
        assert snapshot_releases[0]["id"] == release_id_for_head(head.id)
        assert snapshot_releases[0]["reply_to"] == "h-comp"
        assert snapshot_releases[0]["outcome"] is None

        # Verify deterministic reasoning IDs (no collision across pred & succ).
        reasoning_ids = [m["id"] for m in snapshot_messages if m["role"] == "reasoning"]
        assert reasoning_ids == [
            reasoning_id("root", "t1", 0),
            reasoning_id("root", "t1", 1),
        ]
        # Both message() calls remain individually projected at their positions.
        texted = [
            m["text"]
            for m in snapshot_messages
            if m["role"] == "assistant" and m["state"] == "sent"
        ]
        assert texted == ["part one", "attached a.png", "part two", "attached b.pdf"]
        assert rows("SELECT state FROM main_thread_events ORDER BY seq") == [
            {"state": "completed"},
            {"state": "completed"},
        ]
        assert (await main.steers_for_head(head.id))[0].state == "projected"

        # Restart + re-replay from stale cursor=None (simulating lost ack after
        # commit): must produce byte-identical transcript and single release.
        restarted = await MainThread.open()
        stub_admission(restarted)
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute("UPDATE main_thread_runner SET cursor=NULL")
        rep_again = _main_replay.completed_turns_composite(
            hist,
            None,
            claimed.delivery_id,
            True,
            await restarted.steers_for_head(head.id),
        )
        await restarted.project_composite(
            "root", None, [rep_again.turns[0].turn], rep_again.next_cursor
        )
        assert (
            rows("SELECT id,role,text,delivery_id,state FROM messages ORDER BY rowid")
            == snapshot_messages
        )
        assert rows("SELECT * FROM main_thread_reply_releases") == snapshot_releases

        # Silent composite turn (no message() calls) queues at most ONE notice:<head>.
        silent_head = await restarted.enqueue(
            inbound("h-silent", stamp=10, channel="imessage", route="chat-1")
        )
        silent_claimed = await restarted.claim_next()
        await restarted.transition(silent_head.id, "running")
        silent_turn = ReplayTurn(
            "t-silent", "completed", silent_claimed.delivery_id, (("rs", "web only"),)
        )
        await restarted.project_composite(
            "root", rep.next_cursor, [silent_turn], "end-silent"
        )
        assert rows(
            "SELECT external_message_id FROM main_thread_events WHERE channel='host'"
        ) == [{"external_message_id": f"notice:{silent_head.id}"}]

    asyncio.run(asyncio.wait_for(check(), 10))


def test_nm283_s3_pure_stop_planning_owner_distinction_and_fail_closed():
    """NM-283 S3: stop_plan + plan_stop distinguish predecessor vs continuation
    ownership, dedupe aborts across multi-steer owner sets, and fail closed
    when running turn ownership is unproven."""
    from nm_svc_agent import _main_replay

    async def check():
        main = await MainThread.open()
        await bind_fixture(main)

        head = await main.enqueue(
            inbound("h-plan", stamp=0, channel="imessage", route="chat-1")
        )
        claimed = await main.claim_next()
        await main.transition(head.id, "running")
        s1 = await main.enqueue(
            inbound("s1", stamp=1, channel="imessage", route="chat-1")
        )
        s2 = await main.enqueue(
            inbound("s2", stamp=2, channel="imessage", route="chat-1")
        )
        s3 = await main.enqueue(
            inbound("s3", stamp=3, channel="imessage", route="chat-1")
        )
        s_fb = await main.enqueue(
            inbound("s-fb", stamp=4, channel="imessage", route="chat-1")
        )
        r1 = await main.reserve_steer(head.id)
        r2 = await main.reserve_steer(head.id)
        r3 = await main.reserve_steer(head.id)
        await main.reserve_steer(head.id)
        await main.settle_steer_dropped(s_fb.id, status="dropped")
        await main.mark_steer_queued(s1.id)
        await main.mark_steer_queued(s2.id)
        await main.mark_steer_queued(s3.id)
        await main.request_stop(s1.id, channel="imessage", external_thread="chat-1")

        sp = await main.stop_plan(head.id)
        assert sp is not None
        assert sp.head_id == head.id
        assert sp.requested_by == "imessage"
        assert sp.awaiting_fallback_ids == (s_fb.id,)

        # Case A: predecessor running with s1 delivered in-turn -> abort names head!
        pred_open = [
            {
                "id": "in-h",
                "role": "user",
                "delivery_id": claimed.delivery_id,
                "content": [],
            },
            {
                "id": "in-s1",
                "role": "user",
                "delivery_id": r1.delivery_id,
                "content": [],
            },
            {
                "id": "st-s1",
                "role": "system",
                "event": "delivery_status",
                "delivery_id": r1.delivery_id,
                "method": "steer",
                "status": "delivered",
                "content": [],
            },
        ]
        rep_a = _main_replay.completed_turns_composite(
            pred_open, None, sp.head_delivery_id, False, sp.steers
        )
        dec_a = _main_replay.plan_stop(
            head_delivery_id=sp.head_delivery_id,
            steers=sp.steers,
            replay=rep_a,
            idle=False,
            awaiting_fallback_ids=set(sp.awaiting_fallback_ids),
        )
        assert dec_a.running_owner == "predecessor"
        assert dec_a.owner_delivery_ids == (claimed.delivery_id,)
        assert dec_a.abort_delivery_id == claimed.delivery_id
        assert dec_a.need_clear_steering is True
        assert dec_a.settle_delivered_ids == (s1.id,)
        assert dec_a.cancel_awaiting_fallback_ids == (s_fb.id,)
        assert dec_a.ready_to_finalize is False

        # Case B: continuation running owned by opening steers (s1, s2), with s3
        # delivered mid-continuation -> owner set is ONLY (s1, s2), NOT s3 or head.
        cont_open = [
            {
                "id": "in-h",
                "role": "user",
                "delivery_id": claimed.delivery_id,
                "content": [],
            },
            {
                "id": "end-p",
                "role": "system",
                "event": "served_turn_end",
                "data": {"turn_id": "tp", "reason": "completed"},
            },
            {
                "id": "start-c",
                "role": "system",
                "event": "turn_start",
                "data": {"turn": 2, "turn_id": "tc", "cause": None},
            },
            {
                "id": "in-s1",
                "role": "user",
                "delivery_id": r1.delivery_id,
                "content": [],
            },
            {
                "id": "st-s1",
                "role": "system",
                "event": "delivery_status",
                "delivery_id": r1.delivery_id,
                "method": "steer",
                "status": "delivered",
                "content": [],
            },
            {
                "id": "in-s2",
                "role": "user",
                "delivery_id": r2.delivery_id,
                "content": [],
            },
            {
                "id": "st-s2",
                "role": "system",
                "event": "delivery_status",
                "delivery_id": r2.delivery_id,
                "method": "steer",
                "status": "delivered",
                "content": [],
            },
            {
                "id": "asst-1",
                "role": "assistant",
                "content": [{"type": "text", "text": "mid-continuation"}],
            },
            {
                "id": "in-s3",
                "role": "user",
                "delivery_id": r3.delivery_id,
                "content": [],
            },
            {
                "id": "st-s3",
                "role": "system",
                "event": "delivery_status",
                "delivery_id": r3.delivery_id,
                "method": "steer",
                "status": "delivered",
                "content": [],
            },
        ]
        rep_b = _main_replay.completed_turns_composite(
            cont_open, None, sp.head_delivery_id, False, sp.steers
        )
        dec_b = _main_replay.plan_stop(
            head_delivery_id=sp.head_delivery_id,
            steers=sp.steers,
            replay=rep_b,
            idle=False,
            awaiting_fallback_ids=set(sp.awaiting_fallback_ids),
        )
        assert dec_b.running_owner == "continuation"
        assert dec_b.owner_delivery_ids == (r1.delivery_id, r2.delivery_id)
        assert dec_b.abort_delivery_id == r1.delivery_id
        # Dedupe: if any member of owner_delivery_ids was already aborted, no second abort.
        dec_b_dedup = _main_replay.plan_stop(
            head_delivery_id=sp.head_delivery_id,
            steers=sp.steers,
            replay=rep_b,
            idle=False,
            awaiting_fallback_ids=set(sp.awaiting_fallback_ids),
            aborts_sent={r2.delivery_id},
        )
        assert dec_b_dedup.abort_delivery_id is None

        # Case C: uncertain running turn (turn_start only, no steer delivered row yet)
        # fails closed: no unconditioned abort, not ready to finalize.
        uncertain = [
            {
                "id": "in-h",
                "role": "user",
                "delivery_id": claimed.delivery_id,
                "content": [],
            },
            {
                "id": "end-p",
                "role": "system",
                "event": "served_turn_end",
                "data": {"turn_id": "tp", "reason": "completed"},
            },
            {
                "id": "start-u",
                "role": "system",
                "event": "turn_start",
                "data": {"turn": 2, "turn_id": "tu", "cause": None},
            },
        ]
        rep_c = _main_replay.completed_turns_composite(
            uncertain, None, sp.head_delivery_id, False, sp.steers
        )
        dec_c = _main_replay.plan_stop(
            head_delivery_id=sp.head_delivery_id,
            steers=sp.steers,
            replay=rep_c,
            idle=False,
            awaiting_fallback_ids=set(sp.awaiting_fallback_ids),
        )
        assert dec_c.running_owner == "uncertain"
        assert dec_c.abort_delivery_id is None
        assert dec_c.ready_to_finalize is False

        # Case D: all steers reconciled and idle -> ready_to_finalize is True.
        await main.settle_steer_delivered(s1.id)
        await main.cancel_stopped_steer(s2.id, status="dropped")
        await main.cancel_stopped_steer(s3.id, status="dropped")
        await main.cancel_stopped_steer(s_fb.id, status="dropped")
        sp_done = await main.stop_plan(head.id)
        rep_d = _main_replay.completed_turns_composite(
            [
                *pred_open,
                {
                    "id": "end-p",
                    "role": "system",
                    "event": "served_turn_end",
                    "data": {"turn_id": "tp", "reason": "user_stop"},
                },
            ],
            None,
            sp_done.head_delivery_id,
            True,
            sp_done.steers,
        )
        dec_d = _main_replay.plan_stop(
            head_delivery_id=sp_done.head_delivery_id,
            steers=sp_done.steers,
            replay=rep_d,
            idle=True,
            awaiting_fallback_ids=set(sp_done.awaiting_fallback_ids),
        )
        assert dec_d.running_owner == "none"
        assert dec_d.ready_to_finalize is True
        assert dec_d.need_clear_steering is False
        assert dec_d.status_check_delivery_ids == ()

    asyncio.run(asyncio.wait_for(check(), 10))


def test_nm283_s3_immutable_release_assembly_outbox_and_legacy_rollback_compat():
    """NM-283 S3: pure release assembly enforces ordering, duplicate media,
    first non-null reply_to, and exact UTF-16/part limits; release-aware outbox
    excludes held rows until release while preserving legacy unheld rows;
    terminal sent/dropped ack empties BOTH new and copied pre-NM-283 _OUTBOX."""
    from nm_svc_agent.main_thread import (
        MESSAGE_PRESENTATION,
        HeldSource,
        Media,
        assemble_reply_release,
        release_id_for_head,
    )

    # Exact copy of pre-NM-283 _OUTBOX SQL for rollback-safety proof.
    PRE_NM283_OUTBOX = """SELECT * FROM (
        SELECT o.id,o.event_id,e.external_thread,o.payload,e.format,e.verbosity,
            e.max_chunk_chars,NULL AS media,NULL AS artifact_id,NULL AS name,
            NULL AS mime,NULL AS size,r.reaction,
            CASE WHEN r.id IS NOT NULL THEN e.external_message_id END AS reply_to,
            coalesce(o.created_at,'') AS at,0 AS rank,o.seq,o.acknowledged_at AS acked
        FROM main_thread_outbound o JOIN main_thread_events e ON e.id=o.event_id
        LEFT JOIN main_thread_reactions r ON r.id=o.reaction_id
        WHERE o.channel='imessage'
        UNION ALL
        SELECT id,NULL,NULL,text,:format,:verbosity,0,NULL,NULL,NULL,NULL,NULL,NULL,
            reply_to,created_at,0,seq,acknowledged_at
        FROM main_thread_messages
        UNION ALL
        SELECT a.id,NULL,NULL,'attached '||a.name,:format,:verbosity,0,a.id,
            a.artifact_id,a.name,a.mime,a.size,NULL,m.reply_to,m.created_at,1,a.seq,
            a.acknowledged_at
        FROM main_thread_message_media a JOIN main_thread_messages m ON m.id=a.message_id
    ) WHERE acked IS NULL ORDER BY at,rank,seq LIMIT 1"""

    def legacy_next():
        with closing(connect("agent")) as db, transaction(db):
            return db.execute(
                PRE_NM283_OUTBOX,
                {
                    "format": MESSAGE_PRESENTATION.format,
                    "verbosity": MESSAGE_PRESENTATION.verbosity,
                },
            ).fetchone()

    # Pure assembly: ordering, duplicate media preservation, first non-null reply_to.
    dup_a = Media("mm-1", "art-dup", "dup.png", "image/png", 50)
    dup_b = Media("mm-2", "art-dup", "dup.png", "image/png", 50)
    other = Media("mm-3", "art-2", "doc.pdf", "application/pdf", 80)
    bundle = assemble_reply_release(
        "head-1",
        (
            HeldSource("m1", "first", None, (dup_a,)),
            HeldSource("m2", "second", "reply-first", (other, dup_b)),
            HeldSource("m3", "third", "reply-later", ()),
        ),
    )
    assert bundle.release_id == release_id_for_head("head-1")
    assert bundle.text == "first\n\nsecond\n\nthird"
    assert bundle.reply_to == "reply-first"
    assert bundle.media == (dup_a, other, dup_b)
    assert bundle.source_message_ids == ("m1", "m2", "m3")

    # Exact UTF-16 astral boundary: 4998*2 + 2 ("\n\n") + 2 = 10_000 vs 10_001.
    ok_astral = assemble_reply_release(
        "head-astral",
        (HeldSource("m1", "😀" * 4998, None, ()), HeldSource("m2", "😀", None, ())),
    )
    assert ok_astral.text == ("😀" * 4998) + "\n\n😀"
    with pytest.raises(ThreadInvariant, match="reply text exceeds provider limit"):
        assemble_reply_release(
            "head-astral",
            (
                HeldSource("m1", "😀" * 4998, None, ()),
                HeldSource("m2", "😀a", None, ()),
            ),
        )
    # Exact part boundary: 1 text + 99 media = 100 OK; 100 media refused.
    media_99 = tuple(
        Media(f"mm-{i}", f"art-{i}", f"f{i}.txt", "text/plain", 1) for i in range(99)
    )
    assert (
        len(
            assemble_reply_release(
                "head-99", (HeldSource("m1", "ok", None, media_99),)
            ).media
        )
        == 99
    )
    with pytest.raises(ThreadInvariant, match="reply parts exceed provider limit"):
        assemble_reply_release(
            "head-100",
            (
                HeldSource("m1", "ok", None, media_99),
                HeldSource(
                    "m2",
                    "more",
                    None,
                    (Media("mm-99", "art-99", "f99.txt", "text/plain", 1),),
                ),
            ),
        )

    async def check():
        main = await MainThread.open()
        await bind_fixture(main)

        # Unheld legacy message + media (committed outside hold path).
        legacy_msg_id = await main.add_message(
            "legacy body",
            None,
            [
                {
                    "artifact_id": "art-leg",
                    "name": "leg.txt",
                    "mime": "text/plain",
                    "size": 5,
                }
            ],
        )

        # Active iMessage head with 2 held calls + duplicate artifact across calls.
        head1 = await main.enqueue(
            inbound("h-out-1", stamp=0, channel="imessage", route="chat-1")
        )
        head1_ref = await main.enqueue(
            inbound("h-ref-2", stamp=1, channel="imessage", route="chat-1")
        )
        await main.claim_next()
        await main.transition(head1.id, "running")
        await main.add_held_message(
            "held one",
            None,
            [
                {
                    "artifact_id": "art-same",
                    "name": "same.png",
                    "mime": "image/png",
                    "size": 9,
                }
            ],
        )
        await main.add_held_message(
            "held two",
            head1.id,
            [
                {
                    "artifact_id": "art-mid",
                    "name": "mid.pdf",
                    "mime": "application/pdf",
                    "size": 12,
                },
                {
                    "artifact_id": "art-same",
                    "name": "same.png",
                    "mime": "image/png",
                    "size": 9,
                },
            ],
        )
        await main.add_held_message("held three", head1_ref.id, [])

        # Release-aware outbox sees ONLY the legacy unheld text + media while held
        # messages are unreleased (never leaks held rows).
        out_leg_text = await main.next_outbound_with_releases("imessage")
        assert out_leg_text is not None
        assert out_leg_text.id == legacy_msg_id
        assert out_leg_text.release_id is None
        assert out_leg_text.release_media == ()
        assert await main.ack_outbound("imessage", legacy_msg_id) is True

        out_leg_media = await main.next_outbound_with_releases("imessage")
        assert out_leg_media is not None
        assert out_leg_media.media is not None
        assert out_leg_media.media.artifact_id == "art-leg"
        assert out_leg_media.release_id is None
        assert await main.ack_outbound("imessage", out_leg_media.id) is True

        # Held calls remain invisible to release-aware outbox until release exists.
        assert await main.next_outbound_with_releases("imessage") is None

        # Create release -> appears as ONE Outbound bundle with ordered text & media.
        rel = await main.create_reply_release(head1.id)
        assert rel is not None and rel.id == release_id_for_head(head1.id)
        assert await main.create_reply_release(head1.id) == rel  # idempotent
        bundled = await main.next_outbound_with_releases("imessage")
        assert bundled is not None
        assert bundled.id == rel.id
        assert bundled.release_id == rel.id
        assert bundled.event_id == head1.id
        assert bundled.external_thread == "chat-1"
        assert bundled.payload == "held one\n\nheld two\n\nheld three"
        assert bundled.reply_to == "h-out-1"  # first non-null target in call order
        assert [m.artifact_id for m in bundled.release_media] == [
            "art-same",
            "art-mid",
            "art-same",
        ]
        # Lookup by id works too.
        assert await main.outbound_with_releases("imessage", rel.id) == bundled

        # Terminal sent ack empties BOTH release-aware outbox AND copied pre-NM-283 _OUTBOX.
        acked = await main.ack_reply_release(rel.id, outcome="sent")
        assert acked is not None and acked.outcome == "sent" and acked.acknowledged_at
        assert await main.next_outbound_with_releases("imessage") is None
        assert await main.next_outbound("imessage") is None
        assert legacy_next() is None

        # Finish head1, test permanent whole-release drop on head2 -> also empties both.
        await main.transition(head1.id, "completed", "completed")
        head2 = await main.enqueue(
            inbound("h-out-2", stamp=5, channel="imessage", route="chat-1")
        )
        await main.claim_next()
        await main.transition(head2.id, "running")
        await main.add_held_message(
            "dropped bundle",
            head2.id,
            [{"artifact_id": "art-d", "name": "d.png", "mime": "image/png", "size": 7}],
        )
        rel2 = await main.create_reply_release(head2.id)
        assert (await main.next_outbound_with_releases("imessage")).id == rel2.id
        dropped = await main.ack_reply_release(rel2.id, outcome="dropped")
        assert dropped is not None and dropped.outcome == "dropped"
        assert await main.next_outbound_with_releases("imessage") is None
        assert await main.next_outbound("imessage") is None
        assert legacy_next() is None

    asyncio.run(asyncio.wait_for(check(), 10))


def test_nm283_s2_dormant_helpers_unreachable_from_production_code():
    """Architecture / call-site gate: NM-283 S2 & S3 dormant helpers and tables
    may only be referenced from their own dormant definitions and focused tests
    until Slice 4 activation."""
    import ast
    from pathlib import Path

    from nm_svc_agent import imessage, imessage_contract, main_thread

    # Dependency direction & shared contract identity.
    assert imessage.utf16_units is imessage_contract.utf16_units
    assert main_thread.utf16_units is imessage_contract.utf16_units
    assert (
        imessage.MAX_TEXT_UNITS
        == main_thread.MAX_TEXT_UNITS
        == imessage_contract.MAX_TEXT_UNITS
        == 10_000
    )

    repo_root = Path(__file__).resolve().parents[1]
    agent_src = repo_root / "services" / "agent" / "src" / "nm_svc_agent"
    tests_dir = repo_root / "tests"

    # imessage_contract.py must remain strictly dependency-neutral (stdlib only).
    contract_tree = ast.parse((agent_src / "imessage_contract.py").read_text())
    for node in ast.walk(contract_tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0, "imessage_contract.py must not use relative imports"
            mod = node.module or ""
            assert not mod.startswith(("nm_svc_agent", "nm_core", "nm_platform"))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(
                    ("nm_svc_agent", "nm_core", "nm_platform")
                )

    # main_thread.py and _main_replay.py must never import imessage.py.
    for mod_name in ("main_thread.py", "_main_replay.py"):
        mod_tree = ast.parse((agent_src / mod_name).read_text())
        for node in ast.walk(mod_tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != "imessage"
                assert all(alias.name != "imessage" for alias in node.names)
            elif isinstance(node, ast.Import):
                assert all(not alias.name.endswith("imessage") for alias in node.names)

    dormant_main_thread = frozenset(
        {
            # S2
            "reserve_steer",
            "mark_steer_queued",
            "settle_steer_delivered",
            "settle_steer_dropped",
            "cancel_stopped_steer",
            "mark_steers_projected",
            "steers_for_head",
            "request_stop",
            "stop_chat",
            "add_held_message",
            "drop_held_release",
            "ack_reply_release",
            "finalize_stopped_head",
            "release_id_for_head",
            "aggregate_refusal",
            "join_reply_texts",
            "_steer_delivery_id",
            "_steer_row",
            "_steer_by_event",
            "_steers_for_head",
            "_release_row",
            "_logical_head_for_stop",
            "_cancel_steer_under_stop",
            "_ack_held_sources",
            "_drop_held_release",
            # S3
            "stop_plan",
            "create_reply_release",
            "project_composite",
            "next_outbound_with_releases",
            "outbound_with_releases",
            "assemble_reply_release",
            "_load_held_sources",
            "_create_reply_release",
            "_stop_plan",
            "_project_turn_composite",
            "_OUTBOX_WITH_RELEASES",
            "_outbound_with_releases",
        }
    )
    dormant_replay = frozenset(
        {
            "CompositeOwner",
            "CompositeTurn",
            "CompositeReplay",
            "StopDecision",
            "_unique_order",
            "_steered_composite",
            "_opening_steers",
            "_merge_composite_steps",
            "_first_mapped_steer_index",
            "_successor_part",
            "_delivery_part_composite",
            "_wake_part_composite",
            "classify_segment_composite",
            "_segments_composite",
            "_has_unresolved_steer",
            "_build_single_turn",
            "_coalesce_chain",
            "completed_turns_composite",
            "plan_stop",
        }
    )
    dormant_imessage = frozenset(
        {
            "release_idempotency_key",
            "build_multipart_message_body",
            "send_multipart",
            "send_reply",
            "_init_release_media",
            "_advance_release_medium",
            "_retry_or_drop_release_medium",
            "_drop_release_medium",
            "_release_uploaded_ids",
            "_drop_whole_release",
            "_cleanup_release_media",
        }
    )
    dormant_helpers = dormant_main_thread | dormant_replay | dormant_imessage
    dormant_tables = (
        "main_thread_steers",
        "main_thread_message_holds",
        "main_thread_reply_releases",
        "imessage_release_media",
    )

    def referenced_names(node: ast.AST) -> set[str]:
        found = set()
        for child in ast.walk(node):
            if isinstance(child, ast.Name):
                found.add(child.id)
            elif isinstance(child, ast.Attribute):
                found.add(child.attr)
            elif isinstance(child, ast.ImportFrom):
                for alias in child.names:
                    found.add(alias.name)
        return found

    def string_literals(node: ast.AST) -> list[str]:
        return [
            child.value
            for child in ast.walk(node)
            if isinstance(child, ast.Constant) and isinstance(child.value, str)
        ]

    def check_module_body(
        mod_name: str,
        tree: ast.Module,
        *,
        allowed_defs: frozenset[str],
        allowed_assigns: frozenset[str] = frozenset(),
        allowed_classes: dict[str, frozenset[str]] | None = None,
        allowed_import_modules: frozenset[str] = frozenset(),
    ):
        allowed_classes = allowed_classes or {}
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign) and all(
                isinstance(t, ast.Name) and t.id in allowed_assigns
                for t in stmt.targets
            ):
                continue
            if (
                isinstance(stmt, ast.ImportFrom)
                and stmt.module in allowed_import_modules
            ):
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if stmt.name in allowed_defs:
                    continue
                hits = referenced_names(stmt) & dormant_helpers
                assert not hits, f"{mod_name}.{stmt.name} calls dormant helpers: {hits}"
                for text in string_literals(stmt):
                    for table in dormant_tables:
                        assert table not in text, (
                            f"{mod_name}.{stmt.name} references dormant table {table}"
                        )
            elif isinstance(stmt, ast.ClassDef):
                if stmt.name in allowed_defs:
                    continue
                class_allowed = allowed_classes.get(stmt.name, frozenset())
                for member in stmt.body:
                    if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if member.name in class_allowed:
                            continue
                        hits = referenced_names(member) & dormant_helpers
                        assert not hits, (
                            f"{mod_name}.{stmt.name}.{member.name} calls dormant helpers: {hits}"
                        )
                        for text in string_literals(member):
                            for table in dormant_tables:
                                assert table not in text, (
                                    f"{mod_name}.{stmt.name}.{member.name} references dormant table {table}"
                                )
                    else:
                        hits = referenced_names(member) & dormant_helpers
                        assert not hits, (
                            f"{mod_name}.{stmt.name} body references dormant helpers: {hits}"
                        )
                        for text in string_literals(member):
                            for table in dormant_tables:
                                assert table not in text, (
                                    f"{mod_name}.{stmt.name} body references dormant table {table}"
                                )
            else:
                hits = referenced_names(stmt) & dormant_helpers
                assert not hits, (
                    f"{mod_name} top-level statement references dormant helpers: {hits}"
                )
                for text in string_literals(stmt):
                    for table in dormant_tables:
                        assert table not in text, (
                            f"{mod_name} top-level statement references dormant table {table}"
                        )

    # 1. Inspect every production file in services/agent/src/nm_svc_agent/.
    for path in sorted(agent_src.glob("*.py")):
        tree = ast.parse(path.read_text())
        if path.name == "imessage_contract.py":
            check_module_body(
                path.name, tree, allowed_defs=frozenset({"join_reply_texts"})
            )
        elif path.name == "main_thread.py":
            check_module_body(
                path.name,
                tree,
                allowed_defs=dormant_main_thread,
                allowed_assigns=frozenset({"_SCHEMA", "_OUTBOX_WITH_RELEASES"}),
                allowed_classes={"MainThread": dormant_main_thread},
                allowed_import_modules=frozenset({"imessage_contract"}),
            )
        elif path.name == "_main_replay.py":
            check_module_body(path.name, tree, allowed_defs=dormant_replay)
        elif path.name == "imessage.py":
            check_module_body(
                path.name,
                tree,
                allowed_defs=dormant_imessage,
                allowed_assigns=frozenset({"_ADAPTER_SCHEMA"}),
                allowed_classes={
                    "Linq": dormant_imessage,
                    "IMessageAdapter": dormant_imessage,
                },
            )
        else:
            check_module_body(path.name, tree, allowed_defs=frozenset())

    # 2. Across tests/, only the focused NM-283 test modules may reference
    # dormant helpers until Slice 4.
    allowed_test_files = {
        "test_native_agent_main_thread.py",
        "test_native_agent_message.py",
        "test_native_agent_imessage.py",
        "test_native_agent_main_runner.py",
    }
    for path in sorted(tests_dir.glob("*.py")):
        if path.name in allowed_test_files:
            continue
        tree = ast.parse(path.read_text())
        hits = referenced_names(tree) & dormant_helpers
        assert not hits, (
            f"Non-focused test file {path.name} references dormant helpers: {hits}"
        )
