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
        assert await main.join_run(head.id) == [follow.id]  # a web event ends it
        claimed = await main.claim_next(join=head.id)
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
        assert await main.claim_next(join=head.id) == claimed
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
        assert (await main.claim_next(join=web.id)).joined == ()

    asyncio.run(asyncio.wait_for(check(), 10))


def test_joined_texts_complete_with_one_reply_and_unheld_claims_join_nothing():
    async def check():
        main = await MainThread.open()
        await bind_fixture(main)
        head = await main.enqueue(inbound("head", channel="imessage"))
        await main.enqueue(inbound("follow", stamp=1, channel="imessage"))
        other = await main.enqueue(
            inbound("other", stamp=2, channel="imessage", route="other")
        )
        await main.claim_next(join=head.id)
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
        # Without a held head, a claim takes one event.
        later = await main.enqueue(inbound("later", stamp=3, channel="imessage"))
        assert (await main.claim_next()).joined == ()
        assert (await main.queue())["queue"][0]["event_id"] == later.id
        assert (await main.active()).id == other.id

    asyncio.run(asyncio.wait_for(check(), 10))
