import asyncio
import io
import json
from contextlib import asynccontextmanager
from threading import Event
from urllib.parse import urlencode

import httpx2
import pytest
from nm_core.db import DatabaseBusy
from nm_svc_board import collaboration
from nm_svc_board import stream as transport
from nm_svc_board.app import app
from test_board import AGENT, batch, rectangle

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
async def sse(board_id, after, presence):
    incoming = asyncio.Queue()
    outgoing = asyncio.Queue()
    incoming.put_nowait({"type": "http.request", "body": b""})
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": f"{API}/boards/{board_id}/watch",
        "query_string": urlencode({"after": after, "presence_id": presence}).encode(),
        "headers": [(b"x-neenmachine-author", b"crawler")],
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


async def next_event(take, timeout=3.0):
    async with asyncio.timeout(timeout):
        while (frame := await take()) == ": heartbeat\n\n":
            pass
    return parse_frame(frame)


async def work(client, path):
    response = await client.post(
        path + "/presence", json={"status": "working"}, headers=AGENT
    )
    assert response.status_code == 201
    return response.json()["presence_id"]


async def test_gap_replay_registration_race_and_reconnect(monkeypatch):
    async with server() as client:
        board = (await create(client))["id"]
        other = (await create(client))["id"]
        path = f"{API}/boards/{board}"
        a = await work(client, path)
        b = await work(client, path)
        one = (await client.post(path + "/apply", json=batch([rectangle("a")]))).json()
        gap = (
            await client.post(f"{API}/boards/{other}/apply", json=batch([rectangle()]))
        ).json()["cursor"]
        two = (
            await client.post(path + "/apply", json=batch([rectangle("b", x=300)]))
        ).json()
        for value, code in (
            (gap, "cursor_pruned"),
            (two["cursor"] + 1, "cursor_ahead"),
        ):
            error = await client.get(
                f"{path}/watch?presence_id={a}&after={value}", headers=AGENT
            )
            assert error.status_code == 409 and error.json()["code"] == code
            assert (
                error.json()["current_cursor"] == two["cursor"]
                and error.json()["retryable"] is False
            )
        async with sse(board, 0, a) as take:
            snapshot = parse_frame(await take())
            assert "id" not in snapshot and snapshot["event"] == "snapshot"
            assert snapshot["data"]["cursor"] == two["cursor"]
            assert [p["presence_id"] for p in snapshot["data"]["presence"]] == [a, b]
            collision = await client.get(
                f"{path}/watch?presence_id={a}&after=0", headers=AGENT
            )
            assert collision.json() == {
                "code": "presence_attached",
                "detail": "presence already has an attached watch.",
                "retryable": False,
            }
            updated = await client.patch(
                path + "/presence/" + b,
                json={
                    "status": "observing",
                    "focus": ["a"],
                    "target": {"x": 10, "y": 2},
                },
                headers=AGENT,
            )
            assert updated.status_code == 200, updated.text
            edits = await asyncio.wait_for(
                asyncio.gather(
                    *[
                        client.post(path + "/apply", json=batch([rectangle(name, x=x)]))
                        for name, x in (("c", 500), ("d", 700))
                    ]
                ),
                5,
            )
            assert all(res.status_code == 200 for res in edits)
            deltas, presence_events = [], []
            while len(deltas) < 4 or not presence_events:
                data = parse_frame(await take())
                if data["event"] == "delta":
                    deltas.append(data)
                else:
                    presence_events.append(data)
            assert [int(f["id"]) for f in deltas] == sorted(
                [one["cursor"], two["cursor"], *(res.json()["cursor"] for res in edits)]
            )
            assert deltas[0]["data"]["operation_id"] == one["operation_id"]
            assert deltas[0]["data"]["elements"]["a"]["id"] == "a"
            assert len(presence_events) == 1 and "id" not in presence_events[0]
            assert presence_events[0]["data"]["presence"]["status"] == "observing"
        assert app.state.notifier.waiters == {}
        monkeypatch.setattr(transport, "HEARTBEAT", 0.02)
        async with sse(board, int(deltas[-1]["id"]), a) as take:
            assert parse_frame(await take())["event"] == "snapshot"
            assert await take() == ": heartbeat\n\n"
            undone = await client.post(
                f"{path}/operations/{one['operation_id']}/undo", json={}
            )
            assert undone.status_code == 200
            delta = await next_event(take)
            assert delta["data"]["elements"] == {"a": None}
            assert delta["data"]["summary"] == "undo: seed"
            done = await client.delete(path + "/presence/" + a, headers=AGENT)
            assert done.json() == {"presence_id": a, "done": True}
            assert (await next_event(take))["data"]["kind"] == "remove"
            assert await take() == ""
        assert app.state.notifier.waiters == {}


@pytest.mark.parametrize(
    "query",
    [
        "",
        "after=",
        "after=0&after=1",
        "after=-1",
        "after=%2B1",
        "after=١",
        "after=9223372036854775808",
        "after=1.0",
        "after=%200",
    ],
)
async def test_bad_cursor(query):
    async with server() as client:
        result = await client.get(f"{API}/boards/id/watch?{query}", headers=AGENT)
        assert result.status_code == 400
        assert result.json() == {
            "code": "bad_cursor",
            "detail": "watch after must be one non-negative decimal SQLite integer.",
        }


async def test_database_busy_poll_recovers_and_disconnect_during_query_cleans(
    monkeypatch,
):
    monkeypatch.setattr(transport, "HEARTBEAT", 0.02)
    async with server() as client:
        board = (await create(client))["id"]
        path = f"{API}/boards/{board}"
        presence = await work(client, path)
        entered, release = Event(), Event()
        original = collaboration.operations_after
        attempt = 0

        def blocked(*args):
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                raise DatabaseBusy("busy")
            entered.set()
            assert release.wait(5)
            return original(*args)

        monkeypatch.setattr(collaboration, "operations_after", blocked)
        try:
            async with sse(board, 0, presence) as take:
                assert parse_frame(await take())["event"] == "snapshot"
                assert await take() == ": heartbeat\n\n"
                assert await asyncio.to_thread(entered.wait, 3)
            assert not app.state.notifier.waiters
            assert not (await client.get(path + "/read")).json()["presence"][0][
                "connected"
            ]
        finally:
            release.set()


async def test_cancelled_write_wakes_only_after_commit(monkeypatch):
    async with server() as client:
        from nm_svc_board.model import Author

        board = (await create(client))["id"]
        path = f"{API}/boards/{board}"
        presence = await work(client, path)
        entered, release = Event(), Event()
        notifier = app.state.notifier
        wake = asyncio.Event()
        original = notifier._wake

        def observe(board_id):
            assert (
                collaboration.operations_after(board_id, 0, 1)[0]["summary"] == "commit"
            )
            original(board_id)
            wake.set()

        monkeypatch.setattr(notifier, "_wake", observe)

        def write():
            entered.set()
            assert release.wait(5)
            return collaboration.apply(
                board, Author("human"), batch([rectangle()])["operations"], "commit"
            )

        async with sse(board, 0, presence) as take:
            await take()
            task = asyncio.create_task(notifier.write(board, write))
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 3)
                assert not wake.is_set()
            finally:
                release.set()
            await asyncio.wait_for(wake.wait(), 3)
            assert parse_frame(await take())["data"]["summary"] == "commit"


async def test_commit_and_presence_update_between_registration_and_first_replay(
    monkeypatch,
):
    async with server() as client:
        board = (await create(client))["id"]
        path = f"{API}/boards/{board}"
        watcher = await work(client, path)
        peer = await work(client, path)
        registered = app.state.presence.snapshot
        original = collaboration.operations_after
        entered, release = Event(), Event()

        def snapshot(board_id):
            assert app.state.notifier.waiters[board_id]
            return registered(board_id)

        def query(*args):
            entered.set()
            assert release.wait(5)
            return original(*args)

        monkeypatch.setattr(app.state.presence, "snapshot", snapshot)
        monkeypatch.setattr(collaboration, "operations_after", query)
        try:
            async with sse(board, 0, watcher) as take:
                assert parse_frame(await take())["data"]["cursor"] == 0
                assert await asyncio.to_thread(entered.wait, 3)
                updated = await client.patch(
                    path + "/presence/" + peer, json={"status": "new"}, headers=AGENT
                )
                assert updated.status_code == 200
                accepted = await client.post(path + "/apply", json=batch([rectangle()]))
                assert accepted.status_code == 200
                release.set()
                delta, ephemeral = parse_frame(await take()), parse_frame(await take())
                assert int(delta["id"]) == accepted.json()["cursor"]
                assert ephemeral["event"] == "presence" and "id" not in ephemeral
                assert ephemeral["data"]["presence"]["status"] == "new"
        finally:
            release.set()
        assert app.state.notifier.waiters == {}


async def test_watch_append_order_and_replay_during_scene_bootstrap():
    async with server() as client:
        board = (await create(client))["id"]
        path = f"{API}/boards/{board}"
        presence = await work(client, path)
        elements = [rectangle(identifier) for identifier in ("10", "2", "z", "a")]
        async with sse(board, 0, presence) as take:
            assert parse_frame(await take())["event"] == "snapshot"
            accepted = (await client.post(path + "/apply", json=batch(elements))).json()
            scene = (await client.get(path + "/scene")).json()
            delta = parse_frame(await take())
            assert delta["data"]["created_ids"] == ["10", "2", "z", "a"]
            assert scene["cursor"] == accepted["cursor"] == int(delta["id"])
            assert [r["element"]["id"] for r in scene["elements"]] == delta["data"][
                "created_ids"
            ]
            changed = await client.post(
                path + "/apply",
                json={
                    "summary": "update and append",
                    "operations": [
                        {
                            "op": "update",
                            "id": "10",
                            "if_revision": 1,
                            "element": rectangle("10", x=250),
                        },
                        {"op": "add", "element": rectangle("3")},
                    ],
                },
            )
            assert changed.status_code == 200
            update = parse_frame(await take())
            assert update["data"]["created_ids"] == ["3"]
            assert set(update["data"]["elements"]) == {"10", "3"}
        final = (await client.get(path + "/scene")).json()
        async with sse(board, 0, presence) as take:
            assert parse_frame(await take())["event"] == "snapshot"
            assert parse_frame(await take()) == delta
            assert parse_frame(await take()) == update
        assert (await client.get(path + "/scene")).json()["cursor"] == final["cursor"]
        assert (await client.get(path + "/scene")).json()["elements"] == final[
            "elements"
        ]
        history = (await client.get(path + "/history")).json()["items"]
        assert all("created_ids" not in r for r in history)


async def test_rename_reaches_open_watch_and_next_snapshot():
    async with server() as client:
        board = (await create(client, "before"))["id"]
        path = f"{API}/boards/{board}"
        presence = await work(client, path)
        async with sse(board, 0, presence) as take:
            snapshot = await next_event(take)
            assert snapshot["data"]["title"] == "before"
            renamed = await client.patch(path, json={"title": "after"})
            assert renamed.status_code == 200, renamed.text
            title = await next_event(take)
            assert "id" not in title
            assert (title["event"], title["data"]) == ("title", {"title": "after"})
        async with sse(board, 0, presence) as take:
            assert (await next_event(take))["data"]["title"] == "after"
        assert app.state.notifier.waiters == {}
