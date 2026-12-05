import asyncio
import json
import runpy
from datetime import UTC, datetime, timedelta

import pytest
from httpx2 import AsyncByteStream, AsyncClient, MockTransport, Response
from test_board_release import DRIVER

READY = "board startup ready: orphan_cleanup=2 schema=v2 integrity=ok foreign_keys=ok"
SECRET = "PRIVATE_BOARD_TITLE"
PRESENCE = "prs_" + "x" * 32
BOARDS = [f"{index:032x}" for index in range(1, 52)]
API = "/board/api/boards"


@pytest.fixture
def live_log(tmp_path):
    now = datetime.now(UTC)
    path = tmp_path / "board.log"
    entry = {
        "level": "INFO",
        "logger": "nm_core.board",
        "time": now.isoformat(),
        "message": READY,
    }
    path.write_text(json.dumps(entry) + "\n")
    return path, now - timedelta(seconds=1), entry


@pytest.mark.parametrize("invalid", ("stale", "duplicate", "ids", "statuses", "cap"))
def test_live_receipt_requires_one_fresh_count_only_success(live_log, invalid):
    driver = runpy.run_path(str(DRIVER))
    path, since, entry = live_log
    if invalid == "stale":
        entry["time"] = (since - timedelta(seconds=1)).isoformat()
    elif invalid == "ids":
        entry["message"] += f" id={BOARDS[0]}"
    elif invalid == "statuses":
        entry["message"] = READY.replace("integrity=ok", "integrity=failed")
    elif invalid == "cap":
        entry["message"] = READY.replace("cleanup=2", "cleanup=51")
    path.write_text((json.dumps(entry) + "\n") * (2 if invalid == "duplicate" else 1))
    with pytest.raises(driver["CheckFailed"], match="^startup_log$"):
        driver["_startup_receipt"](path, since)


class Watch(AsyncByteStream):
    def __init__(self, heartbeat):
        self.heartbeat = heartbeat
        self.closed = False

    async def __aiter__(self):
        yield b'event: snapshot\ndata: {"text":": heartbeat PRIVATE_BOARD_TITLE"}\n\n'
        if self.heartbeat:
            yield b": heart"
            yield b"beat\n\n"

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize(
    "failure",
    (
        None,
        "health",
        "board_inventory",
        "scene",
        "render_png",
        "watch_heartbeat",
        "presence_cleanup",
        "presence_history",
    ),
)
def test_live_verify_http_contract_and_presence_cleanup(live_log, failure):
    driver = runpy.run_path(str(DRIVER))
    path, since, _ = live_log
    seen = set()
    offsets = []
    mutations = []
    active = False
    deleted = False
    watch = Watch(failure != "watch_heartbeat")

    def respond(request):
        nonlocal active, deleted
        route = request.url.path
        params = request.url.params
        if route == "/board/healthz":
            if failure == "health":
                return Response(302, headers={"Location": "http://127.0.0.1:1/"})
            return Response(200, json={"status": "ok"})
        if route == API:
            offset = int(params["offset"])
            offsets.append(offset)
            assert params["limit"] == "50"
            page = BOARDS[offset : offset + 50]
            if failure == "board_inventory" and offset == 50:
                page = page[:0] + BOARDS[:1]
            return Response(
                200,
                json={
                    "items": [
                        {"id": identifier, "revision": 3, "title": SECRET}
                        for identifier in page
                    ],
                    "total": len(BOARDS),
                    "limit": 50,
                    "offset": offset,
                },
            )
        identifier, endpoint = route.removeprefix(API + "/").split("/", 1)
        assert identifier in BOARDS
        seen.add((identifier, endpoint))
        if request.method != "GET":
            mutations.append((request.method, identifier, endpoint))
        if endpoint in {"read", "scene"}:
            return Response(
                200,
                json={
                    "id": identifier,
                    "revision": 3,
                    "cursor": 17,
                    "elements": SECRET if endpoint == failure else [],
                    "presence": [{"presence_id": PRESENCE}] if active else [],
                },
            )
        if endpoint == "render.png":
            assert params["version"] == "3"
            return Response(
                200,
                headers={"Content-Type": "image/png"},
                content=(
                    SECRET.encode()
                    if failure == "render_png"
                    else b"\x89PNG\r\n\x1a\nfixture"
                ),
            )
        if endpoint == "history":
            assert params["limit"] == "1"
            return Response(
                200,
                json={
                    "items": [
                        {
                            "cursor": 18
                            if deleted and failure == "presence_history"
                            else 17
                        }
                    ]
                },
            )
        if endpoint == "presence" and request.method == "POST":
            active = True
            return Response(201, json={"presence_id": PRESENCE, "cursor": 17})
        if endpoint == f"presence/{PRESENCE}" and request.method == "DELETE":
            assert watch.closed
            active = failure == "presence_cleanup"
            deleted = True
            return Response(200, json={"presence_id": PRESENCE, "done": True})
        if endpoint == "watch":
            assert (
                active and params["after"] == "17" and params["presence_id"] == PRESENCE
            )
            return Response(
                200, headers={"Content-Type": "text/event-stream"}, stream=watch
            )
        pytest.fail("unexpected verifier route")

    async def verify():
        async with AsyncClient(
            transport=MockTransport(respond), base_url="http://127.0.0.1"
        ) as client:
            return await driver["_live_verify"](client, path, since)

    if failure:
        with pytest.raises(driver["CheckFailed"], match=f"^{failure}$"):
            asyncio.run(verify())
    else:
        assert asyncio.run(verify()) == (51, 2)
    if failure in {None, "watch_heartbeat", "presence_cleanup", "presence_history"}:
        assert offsets == [0, 50, 0, 50]
        assert all(
            (identifier, kind) in seen
            for identifier in BOARDS
            for kind in ("read", "scene", "render.png")
        )
        assert mutations == [
            ("POST", BOARDS[0], "presence"),
            ("DELETE", BOARDS[0], f"presence/{PRESENCE}"),
        ]
        assert deleted and watch.closed
    else:
        assert not mutations
