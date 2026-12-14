import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest
from nm_core.db import connect, transaction
from nm_svc_agent.conversations import Conversations, message
from nm_svc_agent.main_thread import ChannelEvent, MainThread, Outbound, Presentation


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
            asyncio.gather(*(MainThread.open() for _ in range(12))), timeout=10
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
        assert w.state == i.state == "queued"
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
        await main.record_outbound(w.id, "reply-w", "web payload")
        assert await main.next_outbound("imessage") is None
        assert not await main.ack_outbound("imessage", "reply-w")
        await main.record_outbound(i.id, "reply-i", "text payload")
        await main.record_outbound(i.id, "reply-i2", "another text reply")
        with pytest.raises(ValueError, match="different reply"):
            await main.record_outbound(i.id, "reply-w", "web payload")
        with pytest.raises(ValueError, match="Unknown source"):
            await main.record_outbound("legacy-message", "reply-invalid", "not queued")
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
        assert await main.next_outbound("web") == Outbound(
            "reply-w", w.id, "thread", "web payload", web.presentation
        )
        assert await main.next_outbound("imessage") == Outbound(
            "reply-i", i.id, "thread", "text payload", imessage.presentation
        )
        assert not await main.ack_outbound("web", "reply-i")
        assert await main.ack_outbound("imessage", "reply-i")
        assert await main.ack_outbound("imessage", "reply-i")
        await main.record_outbound(i.id, "reply-i", "text payload")
        main = await MainThread.open()
        assert (await main.next_outbound("imessage")).id == "reply-i2"
        assert (await main.next_outbound("web")).id == "reply-w"

    asyncio.run(check())
