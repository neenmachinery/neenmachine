import asyncio
import io
import json
from contextlib import asynccontextmanager
from threading import Event

import httpx2
import pytest
from nm_svc_board import storage
from nm_svc_board import stream as transport
from nm_svc_board.app import app

pytestmark = pytest.mark.anyio
API = "/board/api"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@asynccontextmanager
async def server():
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client,
    ):
        yield client


async def create(client, title="stream board"):
    response = await client.post(API + "/boards", json={"title": title})
    assert response.status_code == 201, response.text
    return response.json()


@asynccontextmanager
async def sse(board_id, after):
    incoming = asyncio.Queue()
    outgoing = asyncio.Queue()
    incoming.put_nowait({"type": "http.request", "body": b""})
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": API + "/stream",
        "query_string": f"board_id={board_id}&after={after}".encode(),
        "headers": [],
        "root_path": "",
    }
    task = asyncio.create_task(app(scope, incoming.get, outgoing.put))

    async def take():
        return await asyncio.wait_for(outgoing.get(), 3)

    async def frame():
        envelope = await take()
        assert envelope["type"] == "http.response.body"
        return envelope["body"].decode()

    try:
        start = await take()
        assert start["status"] == 200
        assert dict(start["headers"])[b"content-type"].startswith(b"text/event-stream")
        yield frame
    finally:
        incoming.put_nowait({"type": "http.disconnect"})
        await asyncio.wait_for(task, 6)


def parse_frame(frame):
    fields = {}
    for line in io.StringIO(frame):
        line = line.rstrip("\n")
        if not line:
            break
        name, _, value = line.partition(": ")
        fields[name] = value
    if "data" in fields:
        fields["data"] = json.loads(fields["data"])
    return fields


async def board_frame(frame):
    for _ in range(20):
        chunk = await frame()
        if chunk != ": heartbeat\n\n":
            parsed = parse_frame(chunk)
            assert parsed["event"] == "board"
            return int(parsed["id"]), parsed["data"]
    pytest.fail("expected a board frame, got only heartbeats")


async def test_projection_replay_duplicates_and_restart_match_committed_turn():
    async with server() as client:
        board = await create(client)
        handed = (
            await client.post(
                f"{API}/boards/{board['id']}/handoff", json={"version": 1}
            )
        ).json()
        turn_id = handed["turn"]["turn_id"]
        claimed = (
            await client.post(
                f"{API}/boards/{board['id']}/turns/{turn_id}/claim",
                json={"version": 2},
                headers={"X-Neenmachine-Author": "zeta-board"},
            )
        ).json()
        async with sse(board["id"], 0) as frame:
            events = [await board_frame(frame) for _ in range(3)]
        assert [event[1]["kind"] for event in events] == [
            "board_created",
            "agent_handoff",
            "agent_claimed",
        ]
        assert (
            events[-1][1]["turn"]
            == claimed["turn"]
            == {
                "state": "agent_active",
                "turn_id": turn_id,
                "agent": "zeta-board",
            }
        )
        with storage._connection() as db:
            committed = db.execute(
                "SELECT state,agent_name FROM board_turns WHERE id=?", (turn_id,)
            ).fetchone()
        assert (committed["state"], committed["agent_name"]) == (
            "active",
            "zeta-board",
        )
        first_cursor = events[0][0]
        async with sse(board["id"], first_cursor) as frame:
            replay = [await board_frame(frame) for _ in range(2)]
        assert replay == events[1:]
        async with sse(board["id"], 0) as frame:
            duplicate = await board_frame(frame)
        assert duplicate == events[0]

    async with server(), sse(board["id"], first_cursor) as frame:
        restarted = [await board_frame(frame) for _ in range(2)]
    assert restarted == events[1:]


async def test_pruned_and_future_cursors_reset_once_and_are_actionable(monkeypatch):
    monkeypatch.setattr(storage, "CHANGE_RETENTION", 2)
    async with server() as client:
        board = await create(client)
        old_cursor = board["change_cursor"]
        await create(client, "second")
        await create(client, "third")
        await create(client, "fourth")

        async with sse(board["id"], old_cursor) as frame:
            reset = parse_frame(await frame())
            assert await frame() == ""
        assert reset == {
            "event": "reset",
            "data": {
                "board_id": board["id"],
                "reason": "cursor_pruned",
                "current_cursor": 4,
                "current_version": 1,
            },
        }

        snapshot = (await client.get(f"{API}/boards/{board['id']}/document")).json()
        assert snapshot["change_cursor"] == reset["data"]["current_cursor"]
        async with sse(board["id"], snapshot["change_cursor"]) as frame:
            app.state.notifier.close()
            assert await frame() == ""

    async with server() as client:
        document = (await client.get(f"{API}/boards/{board['id']}/document")).json()
        async with sse(board["id"], document["change_cursor"] + 1) as frame:
            reset = parse_frame(await frame())
            assert await frame() == ""
        assert reset["event"] == "reset"
        assert reset["data"] == {
            "board_id": board["id"],
            "reason": "cursor_ahead",
            "current_cursor": document["change_cursor"],
            "current_version": document["version"],
        }


@pytest.mark.parametrize(
    "query",
    [
        "",
        "&after=",
        "&after=-1",
        "&after=1.0",
        "&after=9223372036854775808",
        "&after=" + "9" * 5_000,
        "&after=1&after=2",
    ],
)
async def test_malformed_cursor_is_400(query):
    async with server() as client:
        board = await create(client)
        response = await client.get(f"{API}/stream?board_id={board['id']}{query}")
        assert (response.status_code, response.json()["code"]) == (400, "bad_cursor")


async def test_heartbeat_missed_wake_disconnect_and_close_cleanup(monkeypatch):
    monkeypatch.setattr(transport, "HEARTBEAT", 0.03)
    async with server() as client:
        board = await create(client)
        async with sse(board["id"], board["change_cursor"]) as frame:
            assert await frame() == ": heartbeat\n\n"
            monkeypatch.setattr(app.state.notifier, "notify", lambda board_id: None)
            saved = await client.put(
                f"{API}/boards/{board['id']}/human",
                json={"version": 1, "elements": []},
            )
            assert saved.status_code == 200
            assert await frame() == ": heartbeat\n\n"
            _, event = await board_frame(frame)
            assert (event["kind"], event["version"]) == ("human_saved", 2)
        assert not app.state.notifier.waiters

        async with sse(board["id"], saved.json()["change_cursor"]) as frame:
            app.state.notifier.close()
            assert await frame() == ""
        assert not app.state.notifier.waiters


async def test_concurrent_commits_have_durable_global_cursors():
    async with server() as client:
        boards = await asyncio.gather(*(create(client, f"board {i}") for i in range(6)))
        responses = await asyncio.gather(
            *(
                client.put(
                    f"{API}/boards/{board['id']}/human",
                    json={"version": 1, "elements": []},
                )
                for board in boards
            )
        )
        assert all(response.status_code == 200 for response in responses)
        cursors = []
        for board in boards:
            async with sse(board["id"], 0) as frame:
                created, saved = await board_frame(frame), await board_frame(frame)
            assert [created[1]["version"], saved[1]["version"]] == [1, 2]
            cursors.extend((created[0], saved[0]))
        assert len(cursors) == len(set(cursors))


async def test_disconnect_drains_inflight_read_and_removes_waiter(monkeypatch):
    started, release, drained = Event(), Event(), Event()
    async with server() as client:
        board = await create(client)
        original = storage.stream_batch
        calls = 0

        def blocked_read(*args):
            nonlocal calls
            calls += 1
            if calls == 1:
                return original(*args)
            started.set()
            try:
                assert release.wait(3)
                return original(*args)
            finally:
                drained.set()

        monkeypatch.setattr(storage, "stream_batch", blocked_read)

        async def connect_then_disconnect():
            async with sse(board["id"], board["change_cursor"]):
                assert await asyncio.to_thread(started.wait, 2)

        task = asyncio.create_task(connect_then_disconnect())
        try:
            assert await asyncio.to_thread(started.wait, 2)
            async with asyncio.timeout(2):
                while app.state.notifier.waiters:
                    await asyncio.sleep(0)
            assert not task.done() and not drained.is_set()
        finally:
            release.set()
            await asyncio.wait_for(task, 5)
        assert drained.is_set() and calls == 2


async def test_cancelled_write_still_wakes_after_commit():
    notifier = transport.Notifier()
    started, release = Event(), Event()

    def write():
        started.set()
        assert release.wait(3)
        return {"id": "board-id"}

    wake = asyncio.Event()
    notifier.waiters["board-id"] = {wake}
    task = asyncio.create_task(notifier.write(write))
    assert await asyncio.to_thread(started.wait, 2)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(wake.wait(), 2)
