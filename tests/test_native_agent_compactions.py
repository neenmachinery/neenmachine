"""Compaction logging, 90-day retention, and read API (NM-260 R1c)."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta

import httpx2
from fastapi import FastAPI
from nm_core.db import connect, transaction
from nm_svc_agent.app import no_store
from nm_svc_agent.main_api import router
from nm_svc_agent.main_thread import MainThread, list_compactions, utc_now
from nm_svc_agent.memory import Memory
from nm_svc_agent.zeta_client import MainThreadRunner


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


def test_compaction_end_frames_record_validated_rows_and_survive_restart(tmp_path):
    async def check():
        thread = await MainThread.open()
        runner = MainThreadRunner(thread, tmp_path / "zeta.sock")
        session = "root_session_abcdef1234"

        # 1. Paired compaction_start + compaction_end with valid int fields.
        await runner._observe_live(
            session,
            {"event": "compaction_start", "session_id": session, "data": {"turn": 2}},
        )
        await runner._observe_live(
            session,
            {
                "event": "compaction_end",
                "session_id": session,
                "data": {"turn": 2, "token_count": 1200},
            },
        )

        # 2. Unpaired compaction_end without token_count.
        await runner._observe_live(
            session,
            {"event": "compaction_end", "session_id": session, "data": {"turn": 5}},
        )

        # 3. compaction_end with non-int token_count and bool turn: ignored, no crash.
        await runner._observe_live(
            session,
            {
                "event": "compaction_end",
                "session_id": session,
                "data": {"token_count": "1200", "turn": True},
            },
        )

        # 4. Out-of-bounds ints and non-dict data also degrade cleanly to NULL.
        await runner._observe_live(
            session,
            {
                "event": "compaction_end",
                "session_id": session,
                "data": {"token_count": -1, "turn": 2**60},
            },
        )

        # 5. Child agent compaction frames are ignored.
        await runner._observe_live(
            session,
            {
                "event": "compaction_end",
                "session_id": session,
                "agent_instance_id": "child-1",
                "data": {"token_count": 999, "turn": 1},
            },
        )

        # Simulate restart: MainThread.open() keeps all recorded rows.
        await MainThread.open()
        result = list_compactions()
        assert result["total_90d"] == 4
        # Stored newest first; reverse to assert in insertion order.
        ordered = list(reversed(result["items"]))
        assert len(ordered) == 4

        first, second, third, fourth = ordered
        assert first["session_id"] == session
        assert first["started_at"] is not None
        assert first["ended_at"] >= first["started_at"]
        assert first["token_count"] == 1200
        assert first["turn"] == 2

        assert second["started_at"] is None
        assert second["token_count"] is None
        assert second["turn"] == 5

        assert third["started_at"] is None
        assert third["token_count"] is None
        assert third["turn"] is None

        assert fourth["started_at"] is None
        assert fourth["token_count"] is None
        assert fourth["turn"] is None

    run(check())


def test_compaction_90_day_prune_on_startup_and_insert():
    async def check():
        thread = await MainThread.open()
        now = datetime.now(UTC)
        expired_startup = utc_now(now - timedelta(days=91))
        recent = utc_now(now - timedelta(days=10))
        expired_insert = utc_now(now - timedelta(days=95))

        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute(
                """INSERT INTO memory_compactions
                   (session_id, started_at, ended_at, token_count, turn)
                   VALUES (?,?,?,?,?)""",
                ("old-startup", None, expired_startup, 5000, 1),
            )
            db.execute(
                """INSERT INTO memory_compactions
                   (session_id, started_at, ended_at, token_count, turn)
                   VALUES (?,?,?,?,?)""",
                ("kept-recent", None, recent, 8000, 2),
            )

        # Startup prunes rows older than 90 days.
        await MainThread.open()
        after_startup = list_compactions()
        assert [row["session_id"] for row in after_startup["items"]] == ["kept-recent"]
        assert after_startup["total_90d"] == 1

        # Insert also prunes rows older than 90 days.
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute(
                """INSERT INTO memory_compactions
                   (session_id, started_at, ended_at, token_count, turn)
                   VALUES (?,?,?,?,?)""",
                ("old-insert", None, expired_insert, 6000, 1),
            )
        await thread.record_compaction("new-live", token_count=9000, turn=3)
        after_insert = list_compactions()
        assert [row["session_id"] for row in after_insert["items"]] == [
            "new-live",
            "kept-recent",
        ]
        assert after_insert["total_90d"] == 2
        with closing(connect("agent")) as db:
            remaining = db.execute(
                "SELECT COUNT(*) FROM memory_compactions"
            ).fetchone()[0]
        assert remaining == 2

    run(check())


def test_compactions_api_limit_bounds_and_no_store():
    async def check():
        thread = await MainThread.open()
        base = datetime.now(UTC) - timedelta(minutes=5)
        for idx in range(3):
            await thread.record_compaction(
                f"sess-{idx}",
                started_at=utc_now(base + timedelta(minutes=idx)),
                ended_at=utc_now(base + timedelta(minutes=idx, seconds=2)),
                token_count=1000 * (idx + 1),
                turn=idx + 1,
            )

        app = FastAPI()
        app.middleware("http")(no_store)
        app.include_router(router)
        app.state.memory = Memory(None, None)

        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # Default limit (50), newest first, no-store header applied.
            default = await client.get("/agent/api/memory/compactions")
            assert default.status_code == 200
            assert default.headers["cache-control"] == "no-store"
            body = default.json()
            assert body["total_90d"] == 3
            assert [row["session_id"] for row in body["items"]] == [
                "sess-2",
                "sess-1",
                "sess-0",
            ]
            assert set(body["items"][0]) == {
                "id",
                "session_id",
                "started_at",
                "ended_at",
                "token_count",
                "turn",
                "cause",
                "outcome",
                "request_tokens",
            }

            # Lower and upper valid bounds.
            one = await client.get("/agent/api/memory/compactions?limit=1")
            assert one.status_code == 200
            assert one.json()["total_90d"] == 3
            assert [row["session_id"] for row in one.json()["items"]] == ["sess-2"]

            hundred = await client.get("/agent/api/memory/compactions?limit=100")
            assert hundred.status_code == 200
            assert len(hundred.json()["items"]) == 3

            # Invalid bounds and non-GET method are rejected.
            for bad in ("0", "101", "-1", "abc"):
                resp = await client.get(f"/agent/api/memory/compactions?limit={bad}")
                assert resp.status_code == 422
                assert resp.json()["code"] == "invalid"

            post_resp = await client.post("/agent/api/memory/compactions", json={})
            assert post_resp.status_code == 405

    run(check())


def test_idle_compaction_fields_are_recorded_and_older_tables_gain_them(tmp_path):
    """zeta session_compact_v1 (ZETA-602) adds `cause`, `outcome`, and
    `request_tokens`; a table from an older release gets them as NULL columns."""

    async def check():
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute(
                """CREATE TABLE memory_compactions (
                    id INTEGER PRIMARY KEY, session_id TEXT NOT NULL,
                    started_at TEXT, ended_at TEXT NOT NULL,
                    token_count INTEGER NULL, turn INTEGER NULL)"""
            )
            db.execute(
                "INSERT INTO memory_compactions (session_id, ended_at) VALUES (?, ?)",
                ("older", utc_now()),
            )
        thread = await MainThread.open()
        runner = MainThreadRunner(thread, tmp_path / "zeta.sock")
        session = "root_session_abcdef1234"
        for end in (
            {
                "turn": 0,
                "cause": "idle",
                "outcome": "committed",
                "token_count": 70000,
                "request_tokens": 76000,
            },
            {"turn": 0, "cause": "idle", "outcome": "cancelled"},
            {"turn": 0, "cause": "later", "outcome": "unknown", "request_tokens": -5},
        ):
            await runner._observe_live(
                session,
                {
                    "event": "compaction_start",
                    "session_id": session,
                    "data": {"turn": 0, "cause": end["cause"]},
                },
            )
            await runner._observe_live(
                session, {"event": "compaction_end", "session_id": session, "data": end}
            )
        fields = (
            "session_id",
            "turn",
            "cause",
            "outcome",
            "token_count",
            "request_tokens",
        )
        items = [
            tuple(row[f] for f in fields)
            for row in reversed(list_compactions()["items"])
        ]
        assert items == [
            ("older", None, None, None, None, None),
            (session, 0, "idle", "committed", 70000, 76000),
            (session, 0, "idle", "cancelled", None, None),
            (session, 0, None, None, None, None),
        ]

    run(check())


def test_idle_compaction_frames_are_recorded_without_a_replay(tmp_path):
    """ZETA-602 runs a compaction on an idle root: its start and end arrive
    while the runner waits idle. Both belong to the one row; a replay on the
    start would join a new stream and drop an end sent before that join."""
    from test_native_agent_main_runner import MainPeer, open_root, run_peer

    async def test(peer, path):
        await open_root(peer, path, await MainThread.open())
        runner = MainThreadRunner(await MainThread.open(), path)
        idle = asyncio.Event()
        wait = runner._wait_while_idle

        async def wait_while_idle(*args):
            idle.set()
            return await wait(*args)

        runner._wait_while_idle = wait_while_idle
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        try:
            await asyncio.wait_for(idle.wait(), 10)
            joins = [m for m, _ in peer.calls].count("session_history_and_subscribe")
            start = {"turn": 0, "cause": "idle"}
            await peer.push_live("compaction_start", data=start)
            end = {
                "turn": 0,
                "cause": "idle",
                "outcome": "committed",
                "token_count": 70000,
                "request_tokens": 76000,
            }
            await peer.push_live("compaction_end", data=end)
            for _ in range(200):
                if list_compactions()["items"]:
                    break
                await asyncio.sleep(0.01)
            items = list_compactions()["items"]
            assert len(items) == 1, "the idle run is recorded once"
            row = items[0]
            assert row["started_at"] is not None, "start and end pair up"
            assert (row["cause"], row["outcome"], row["token_count"]) == (
                "idle",
                "committed",
                70000,
            )
            assert [m for m, _ in peer.calls].count(
                "session_history_and_subscribe"
            ) == joins, "an idle compaction is no reason to replay"
        finally:
            stop.set()
            runner.wake.set()
            await asyncio.wait_for(task, 10)

    run_peer(tmp_path, test, MainPeer)
