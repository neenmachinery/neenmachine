import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest
from nm_core.db import connect, transaction
from nm_svc_agent import main_thread
from nm_svc_agent.conversations import Conversations, message
from nm_svc_agent.main_thread import (
    ChannelEvent,
    MainThread,
    Presentation,
    ReplayTurn,
    ThreadInvariant,
)


def rows(sql, params=()):
    with closing(connect("agent")) as db:
        return [dict(row) for row in db.execute(sql, params)]


def test_open_archives_history_and_old_writer_can_still_open():
    async def check():
        old = await Conversations.open()
        active = (await old.create("Open history"))["id"]
        archived = (await old.create("Archived history"))["id"]
        await old.patch(archived, None, True)
        for index, conv in enumerate((active, archived)):
            await old.bind_session(conv, f"legacy-session-{index}")
            await old.put(
                conv, message(f"message-{index}", "assistant", "Legacy content")
            )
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
        rolled_back = await Conversations.open()
        for conv in (active, archived):
            assert (await rolled_back.detail(conv))["messages"][0][
                "text"
            ] == "Legacy content"
        new_legacy = (await rolled_back.create("Created during rollback"))["id"]
        assert (await MainThread.open()).conversation_id == main.conversation_id
        assert (await rolled_back.row(new_legacy))["archived_at"]
        assert rows("SELECT * FROM messages ORDER BY rowid") == messages
        assert not rows("PRAGMA foreign_key_check")

    asyncio.run(check())


def test_archive_failure_rolls_back_singleton_creation():
    async def check():
        old = await Conversations.open()
        legacy = (await old.create("Legacy history"))["id"]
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
        assert (await old.row(legacy))["archived_at"]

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
            authority="interactive",
            presentation=Presentation(format="markdown", verbosity="normal"),
        )
        imessage = replace(
            web,
            channel="imessage",
            text="text input",
            authority="read_only",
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
            "SELECT channel, text, authority, sent_at FROM main_thread_events ORDER BY channel"
        )
        assert stored == [
            {
                "channel": event.channel,
                "text": event.text,
                "authority": event.authority,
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
        web_out = await main.next_outbound("web")
        text_out = await main.next_outbound("imessage")
        assert web_out.event_id == w.id and web_out.presentation == web.presentation
        assert (
            text_out.event_id == i.id and text_out.presentation == imessage.presentation
        )
        assert not await main.ack_outbound("web", text_out.id)
        assert await main.ack_outbound("imessage", text_out.id)
        assert await main.ack_outbound("imessage", text_out.id)
        main = await MainThread.open()
        assert (await main.next_outbound("imessage")).payload == "another reply"
        assert await main.next_outbound("web") == web_out

    asyncio.run(check())


async def bind_fixture(main):
    # The exact create/recover RPC is not implemented. Seed only a pre-bound session.
    await (await Conversations.open()).bind_session(main.conversation_id, "root")
    enqueue = main.enqueue

    async def fake_status(session):
        return budget_snapshot(session=session)

    async def admit(event, *, observe=fake_status):
        return await enqueue(event, observe=observe)

    main.enqueue = admit


TEST_BUDGET = {
    "request_limit": 10000,
    "token_limit": 20_000_000,
    "provider_turn_limit": 10000,
}


def budget_snapshot(tokens=0, *, session="root"):
    limits = {
        "requests": TEST_BUDGET["request_limit"],
        "tokens": TEST_BUDGET["token_limit"],
        "provider_turns": TEST_BUDGET["provider_turn_limit"],
    }
    return {
        "limits": limits,
        "root_session_id": session,
        "warning_percent": 80,
        "used": {"requests": 0, "tokens": tokens, "provider_turns": 0},
        "remaining": limits | {"tokens": max(0, limits["tokens"] - tokens)},
        "state": "exhausted"
        if tokens >= limits["tokens"]
        else "warning"
        if tokens * 100 >= limits["tokens"] * 80
        else "active",
        "exhausted": ["tokens"] if tokens >= limits["tokens"] else [],
        "in_flight": 0,
        "updated_at": "2026-01-01T00:00:00Z",
    }


def inbound(id, *, stamp=0, channel="web", route="owner"):
    return ChannelEvent(
        channel=channel,
        external_thread=route,
        external_message_id=str(id),
        text=f"input {id}",
        sent_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=stamp),
        authority="interactive" if channel == "web" else "read_only",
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
        assert await main.cancel(second.id)
        await main.transition(first.id, "running")
        turn = ReplayTurn(
            "turn", "completed", first.delivery_id, (("reply", "answer"),)
        )
        with closing(connect("agent")) as db:
            db.execute(
                "CREATE TRIGGER stop_projection BEFORE INSERT ON main_thread_outbound BEGIN SELECT raise(ABORT, 'stop'); END"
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


@pytest.mark.parametrize(
    ("tokens", "expected"),
    [
        (5_000_000, "daily_token_limit"),
        (20_000_000, "tree_budget_exhausted"),
        (200, None),
    ],
    ids=["daily-exhaustion", "outer-exhaustion", "mixed-regression"],
)
def test_overlapping_budget_samples_keep_refusal_and_validation(
    tokens, expected, monkeypatch
):
    monkeypatch.setattr(main_thread, "now", lambda: "2026-12-20T12:00:00Z")

    async def check():
        main = await MainThread.open()
        await bind_fixture(main)
        older = inbound("older")
        newer = inbound("newer", channel="imessage")
        committed = []

        async def new_status(_):
            return budget_snapshot(tokens)

        async def late_status(_):
            newer_receipt = await main.enqueue(newer, observe=new_status)
            assert newer_receipt.reason == expected
            committed.extend(rows("SELECT * FROM main_thread_tree_usage"))
            snapshot = budget_snapshot(100)
            if expected is None:
                snapshot["used"]["requests"] = 1
                snapshot["remaining"]["requests"] -= 1
            return snapshot

        if expected is None:
            with pytest.raises(ThreadInvariant, match="tree accounting regressed"):
                await main.enqueue(older, observe=late_status)
            assert rows("SELECT accepted_events FROM main_thread_daily_admission") == [
                {"accepted_events": 1}
            ]
        else:
            receipt = await main.enqueue(older, observe=late_status)
            assert receipt.state == "refused" and receipt.reason == expected
            assert await main.enqueue(older) == receipt
            assert not rows("SELECT * FROM main_thread_daily_admission")
        assert rows("SELECT * FROM main_thread_tree_usage") == committed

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
                *(
                    main.enqueue(replace(event, text="changed", authority="read_only"))
                    for event in events
                )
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
