"""The dormant main-thread service and API: auth, Q5 stops, SSE, driver."""

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import httpx2
import pytest
from fastapi import FastAPI
from nm_svc_agent import main_service
from nm_svc_agent.conversations import _Database, message
from nm_svc_agent.main_api import router
from nm_svc_agent.main_service import FRAMES, MainThreadService
from nm_svc_agent.main_thread import MainThread, tool_message
from nm_svc_agent.zeta_client import Problem, Unavailable
from test_native_agent_main_runner import (
    MainPeer,
    assert_runner_closed,
    open_root,
    run_peer,
)
from test_native_agent_main_thread import (
    bind_fixture,
    inbound,
    legacy_conversation,
    rows,
)

USER = {"Tailscale-User-Login": "owner@example.com"}


def within(awaitable, seconds=10):
    return asyncio.wait_for(awaitable, seconds)


async def mounted(path=Path("/nonexistent/zeta.sock")):
    """A bound main thread, its service, and an HTTP client for the router."""
    main = await MainThread.open()
    await bind_fixture(main)
    service = await MainThreadService.open(main, path)
    admitted = []

    async def enqueue(event):
        admitted.append(event)
        return await main.enqueue(event)

    service.runner.enqueue = enqueue
    app = FastAPI()
    app.include_router(router)
    app.state.main_thread = service
    client = httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    )
    return main, service, client, admitted


def send(client, delivery=None, headers=USER, **extra):
    body = {"text": "hello", "delivery_id": delivery or str(uuid4()), **extra}
    return within(client.post("/agent/api/main/messages", json=body, headers=headers))


def test_web_message_is_interactive_web_and_idempotent():
    async def check():
        _, _, client, admitted = await mounted()
        async with client:
            delivery = str(uuid4())
            first = await send(client, delivery)
            assert first.status_code == 202
            receipt = first.json()
            assert receipt == {
                "event_id": receipt["event_id"],
                "state": "accepted",
                "position": 0,
            }
            assert (await send(client, delivery)).json() == receipt
            assert len(admitted) == 1
            for extra in (
                {"authority": "read_only"},
                {"channel": "imessage"},
                {"external_thread": "other"},
            ):
                refused = await send(client, **extra)
                assert refused.status_code == 422
                assert refused.json() == {
                    "code": "invalid",
                    "detail": "Invalid agent request.",
                }
            assert len(admitted) == 1
        assert rows(
            "SELECT id,channel,external_thread,external_message_id FROM main_thread_events"
        ) == [
            {
                "id": receipt["event_id"],
                "channel": "web",
                "external_thread": "web",
                "external_message_id": delivery,
            }
        ]

    asyncio.run(check())


@pytest.mark.parametrize("reason", ["daily_event_limit", "tree_budget_exhausted"])
def test_web_retry_admits_pre_upgrade_refusal_once(reason):
    async def check():
        main, _, client, _ = await mounted()
        delivery = str(uuid4())
        await main._db(
            lambda db: db.execute(
                "INSERT INTO main_thread_receipts VALUES (?,?,?,?,?,?,NULL,?)",
                (
                    uuid4().hex,
                    "web",
                    "web",
                    delivery,
                    main.conversation_id,
                    "2026-01-01T00:00:00+00:00",
                    reason,
                ),
            ),
            write=True,
        )
        async with client:
            first, duplicate = await asyncio.gather(
                send(client, delivery), send(client, delivery)
            )
            assert first.status_code == duplicate.status_code == 202
            assert first.json() == duplicate.json()
            event_id = first.json()["event_id"]
            assert rows("SELECT id,text FROM main_thread_events") == [
                {"id": event_id, "text": "hello"}
            ]
            assert rows("SELECT id,event_id,reason FROM main_thread_receipts") == [
                {"id": event_id, "event_id": event_id, "reason": None}
            ]
            assert (
                await send(client, delivery, text="different text")
            ).json() == first.json()

    asyncio.run(check())


def test_web_admits_beyond_old_minute_limit_and_text_length():
    async def check():
        _, _, client, admitted = await mounted()
        async with client:
            responses = await asyncio.gather(*(send(client) for _ in range(21)))
            assert all(response.status_code == 202 for response in responses)
            assert all(response.json()["state"] == "accepted" for response in responses)
        _, _, client, long_admitted = await mounted()
        async with client:
            assert (await send(client, text="x" * 8001)).status_code == 202
        assert len(long_admitted) == 1
        assert len(admitted) == 21

    asyncio.run(check())


@pytest.mark.parametrize(
    "cause,retryable",
    [
        ("engine_unavailable", True),
        ("socket_unavailable", True),
        ("stream_interrupted", True),
        ("protocol_mismatch", False),
        ("mcp_unavailable", False),
    ],
)
def test_unavailable_admission_is_503_with_retryable(cause, retryable):
    async def check():
        _, service, client, _ = await mounted()

        async def unavailable(event):
            raise Unavailable("engine unavailable", cause)

        service.runner.enqueue = unavailable
        async with client:
            response = await send(client)
            assert response.status_code == 503
            assert response.json() == {
                "code": "engine_unavailable",
                "detail": "The agent engine is unavailable.",
                "retryable": retryable,
            }
        assert not rows("SELECT * FROM main_thread_events")

    asyncio.run(check())


def test_web_stops_imessage_events_and_always_names_web():
    async def check():
        main, service, client, _ = await mounted()
        stops = []
        cancel = service.runner.cancel

        async def spy(event_id, **scope):
            stops.append(scope)
            return await cancel(event_id, **scope)

        service.runner.cancel = spy
        running = await main.enqueue(inbound("text", channel="imessage"))
        queued = await main.enqueue(
            inbound("other", stamp=1, channel="imessage", route="other")
        )
        assert (await main.claim_next()).id == running.id
        api = "/agent/api/main/queue"
        async with client:
            wrong = await within(client.post(f"{api}/{queued.id}/abort"))
            assert (wrong.status_code, wrong.json()["code"]) == (409, "not_running")
            wrong = await within(client.post(f"{api}/{running.id}/cancel"))
            assert (wrong.status_code, wrong.json()["code"]) == (409, "not_queued")
            response = await within(client.post(f"{api}/{queued.id}/cancel"))
            assert (response.status_code, response.json()) == (202, {})
            response = await within(client.post(f"{api}/{running.id}/abort"))
            assert (response.status_code, response.json()) == (202, {})
            missing = await within(client.post(f"{api}/unknown/cancel"))
            assert (missing.status_code, missing.json()["code"]) == (404, "not_found")
        assert all(
            scope == {"channel": "web", "external_thread": None, "expect": expect}
            for scope, expect in zip(
                stops,
                ("running", "queued", "queued", "running", "queued"),
                strict=True,
            )
        )
        assert await main.ended(queued.id) == {
            "event_id": queued.id,
            "channel": "imessage",
            "reason": "cancelled_before_send",
            "requested_by": "web",
        }
        assert rows("SELECT event_id,requested_by FROM main_thread_aborts") == [
            {"event_id": running.id, "requested_by": "web"}
        ]

    asyncio.run(check())


def test_history_is_legacy_only_and_read_only():
    async def check():
        old = legacy_conversation(
            "Old", value=message("m-1", "assistant", "legacy reply")
        )
        main, _, client, _ = await mounted()
        async with client:
            listed = (await within(client.get("/agent/api/history"))).json()
            assert [row["id"] for row in listed["conversations"]] == [old]
            assert listed["conversations"][0]["preview"] == "legacy reply"
            detail = await within(client.get(f"/agent/api/history/{old}"))
            assert [m["text"] for m in detail.json()["messages"]] == ["legacy reply"]
            for path in ("", "/audit"):
                hidden = await within(
                    client.get(f"/agent/api/history/{main.conversation_id}{path}")
                )
                assert hidden.status_code == 404
            assert (
                await within(client.post(f"/agent/api/history/{old}"))
            ).status_code == 405

    asyncio.run(check())


def test_search_result_opens_bounded_context_even_before_snapshot_window():
    async def check():
        main, _, client, _ = await mounted()

        def seed(db):
            for index in range(220):
                text = "olderneedle" if index == 5 else f"message {index}"
                _Database._put(
                    db,
                    main.conversation_id,
                    message(
                        f"search-{index:03}", "user" if index % 2 else "assistant", text
                    ),
                )

        await main._db(seed, write=True)
        old_id = legacy_conversation(
            "Older conversation", value=message("other-search", "user", "olderneedle")
        )
        assert old_id != main.conversation_id
        async with client:
            snapshot = (await client.get("/agent/api/main")).json()
            assert "search-005" not in {row["id"] for row in snapshot["messages"]}
            hits = (
                await client.get("/agent/api/main/search", params={"q": "olderneedle"})
            ).json()
            assert [hit["message_id"] for hit in hits["results"]] == ["search-005"]
            context = await client.get("/agent/api/main/search/search-005/context")
            assert context.status_code == 200
            body = context.json()
            assert body["target_id"] == "search-005"
            assert [row["id"] for row in body["messages"]] == [
                f"search-{index:03}" for index in range(14)
            ]
            assert body["has_before"] is False
            assert body["has_after"] is True
            missing = await client.get("/agent/api/main/search/other-search/context")
            assert (missing.status_code, missing.json()["code"]) == (404, "not_found")

    asyncio.run(check())


async def frames(stream, count):
    return [await within(anext(stream), 2) for _ in range(count)]


def test_sse_views_resume_and_expired_cursor(monkeypatch):
    async def check():
        main, service, client, _ = await mounted()
        cursor = (await service.snapshot())["last_event_id"]
        tool = tool_message("root", "call-1", "bash", "running")
        await service._publish(main.conversation_id, "tool", tool)
        await service._publish(
            main.conversation_id, "delta", {"message_key": "m-2", "text": "he"}
        )
        row = message("m-2", "assistant", "hello")
        committed = {k: row[k] for k in ("id", "role", "text", "created_at")}
        await service._publish(
            main.conversation_id,
            "message",
            committed | {"delivery_id": None, "tool": None},
        )
        stream = service.events(cursor)
        got = await frames(stream, 3)
        assert [frame.split("\n")[:2] for frame in got] == [
            [f"id: {cursor + n}", f"event: {kind}"]
            for n, kind in ((1, "tool"), (2, "delta"), (3, "message"))
        ]
        data = [
            json.loads(frame.split("\n")[2].removeprefix("data: ")) for frame in got
        ]
        assert data[0] == tool["tool"]
        assert data[1] == {"message_key": "m-2", "text": "he"}
        assert data[2] == committed | {
            "delivery_id": None,
            "tool": None,
            "state": None,
            "context": None,
        }
        resumed = service.events(cursor + 2)
        assert (await frames(resumed, 1)) == [got[2]]

        monkeypatch.setattr(main_service, "HEARTBEAT", 0.01)
        assert (await frames(resumed, 1)) == [": heartbeat\n\n"]

        for _ in range(FRAMES + 1):
            await service._emit("audit", {})
        with pytest.raises(Problem) as gone:
            service.events(cursor)
        assert gone.value.status == 410
        # A reader that fell behind the retained frames ends; its resume is 410.
        with pytest.raises(StopAsyncIteration):
            await within(anext(resumed), 2)
        async with client:
            response = await within(
                client.get(
                    "/agent/api/main/events",
                    headers={"Last-Event-ID": str(cursor + 2)},
                )
            )
            assert response.status_code == 410
            assert response.json()["code"] == "cursor_expired"
            future = await within(
                client.get(
                    "/agent/api/main/events",
                    headers={"Last-Event-ID": str(service._seq + 1)},
                )
            )
            assert future.status_code == 410

    asyncio.run(check())


def test_queue_frame_names_the_web_stop_of_a_text_turn():
    async def check():
        main, service, client, _ = await mounted()
        event = await main.enqueue(inbound("text", channel="imessage"))
        await service._refresh()
        await main.claim_next()
        await main.transition(event.id, "running")
        async with client:
            await within(client.post(f"/agent/api/main/queue/{event.id}/abort"))
        await service._refresh()
        start = service._seq
        await main.transition(event.id, "cancelled", "user_stop")
        await service._refresh()
        seq, kind, data = service._frames[-1]
        assert (seq, kind) == (start + 1, "queue")
        assert data == {
            "queue": [],
            "active": None,
            "ended": {
                "event_id": event.id,
                "channel": "imessage",
                "reason": "user_stop",
                "requested_by": "web",
            },
        }
        before = [frame for frame in service._frames if frame[1] == "queue"]
        assert [
            f[2]["active"] and f[2]["active"]["abort_requested"] for f in before
        ] == [
            None,
            True,
            None,
        ]

    asyncio.run(check())


def live_tasks():
    names = ("MainThreadRunner.run", "MainThreadService._watch", "Client._read")
    return [
        task
        for task in asyncio.all_tasks()
        if task.get_coro().__qualname__ in names and not task.done()
    ]


@pytest.mark.parametrize("cause", ["socket_unavailable", "protocol_mismatch"])
def test_backoff_ends_on_stop_without_orphans(monkeypatch, cause):
    async def check():
        main, service, _, _ = await mounted()
        runs = []

        async def blocked(stop):
            runs.append(asyncio.get_running_loop().time())
            await main.block(cause)

        monkeypatch.setattr(service.runner, "run", blocked)
        stop = asyncio.Event()
        task = asyncio.create_task(service.run(stop))
        try:
            await asyncio.sleep(0.6)
            if cause == "protocol_mismatch":
                assert len(runs) == 1  # a configuration block waits 60 s
            else:
                assert 2 <= len(runs) <= 4  # 0.25 s doubling, never a busy loop
            stop.set()
            await within(task, 1)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert not live_tasks()
        snapshot = await service.snapshot()
        assert snapshot["status"] == {
            "state": "blocked",
            "cause": cause,
        }

    asyncio.run(check())


def test_stop_cancels_an_attached_runner_at_once(tmp_path):
    async def test(peer, path):
        main = await MainThread.open()
        await open_root(peer, path, main)
        service = await MainThreadService.open(main, path)
        stop = asyncio.Event()
        task = asyncio.create_task(service.run(stop))
        try:
            await within(service.runner.attached.wait(), 5)
            stop.set()
            await within(task, 1)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await assert_runner_closed(peer, service.runner)
        assert not live_tasks()

    run_peer(tmp_path, test, MainPeer)


def test_cutover_has_no_legacy_writes():
    from nm_svc_agent.app import app

    async def check():
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for method, path in (
                ("POST", "conversations"),
                ("PATCH", "conversations/legacy"),
                ("POST", "messages"),
                ("POST", "conversations/legacy/abort"),
                ("PATCH", "history/legacy"),
            ):
                response = await within(
                    client.request(method, f"/agent/api/{path}", json={}, headers=USER)
                )
                assert response.status_code in (404, 405), (
                    f"legacy write route still mounted: {method} {path}"
                )

    asyncio.run(check())


def test_concurrent_submit_positions_and_burst_over_twenty():
    async def check():
        main, service, client, admitted = await mounted()
        # A receipt's position is a snapshot of the queue, which is ordered by
        # send time. Hold each of the two admissions until both are written, so
        # each receipt reads a queue that holds both events.
        admit = service.runner.enqueue
        written = []
        both = asyncio.Event()

        async def held(event):
            receipt = await admit(event)
            written.append(receipt.id)
            if len(written) == 2:
                both.set()
            await within(both.wait())
            return receipt

        service.runner.enqueue = held
        async with client:
            first = await within(asyncio.gather(send(client), send(client)))
            assert all(response.status_code == 202 for response in first)
            assert sorted(response.json()["position"] for response in first) == [0, 1]
            queue = [item["event_id"] for item in (await main.queue())["queue"]]
            by_position = sorted(
                first, key=lambda response: response.json()["position"]
            )
            assert [response.json()["event_id"] for response in by_position] == queue
            service.runner.enqueue = admit
            burst = await within(asyncio.gather(*(send(client) for _ in range(19))))
            assert all(response.status_code == 202 for response in burst)
            assert len(admitted) == 21

    asyncio.run(check())


def test_stop_database_busy_returns_retryable_503(monkeypatch):
    from nm_core.db import DatabaseBusy

    async def check():
        _, service, client, _ = await mounted()

        async def busy(*args, **kwargs):
            raise DatabaseBusy

        monkeypatch.setattr(service.runner, "cancel", busy)
        async with client:
            for action in ("cancel", "abort"):
                response = await within(
                    client.post(f"/agent/api/main/queue/test/{action}", headers=USER)
                )
                assert response.status_code == 503
                assert response.json()["retryable"] is True

    asyncio.run(check())
