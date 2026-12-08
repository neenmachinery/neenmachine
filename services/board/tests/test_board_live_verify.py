import asyncio
import json
import runpy
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest
from httpx2 import AsyncByteStream, AsyncClient, MockTransport, Response
from test_board_release import DRIVER

READY = "board startup ready: orphan_cleanup=2 schema=v3 integrity=ok foreign_keys=ok"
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


@pytest.fixture
def unhealthy_board():
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(503)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def verifier_cli(tmp_path):
    # Run the same script with an isolated checkout root and environment.
    script = tmp_path / "services/board/check/release.py"
    script.parent.mkdir(parents=True)
    shutil.copyfile(DRIVER, script)

    def run(*args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", str(script), "live-verify", *args],
            env={"HOME": str(tmp_path), **env},
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )

    return run


@pytest.mark.parametrize(
    ("dotenv_text", "exports", "receipt", "failure"),
    (
        (
            'export NM_LOG_DIR="{root}/logs with spaces" # comment',
            {},
            "logs with spaces",
            "health",
        ),
        (
            'NM_LOG_DIR="{root}/unused"',
            {"NM_LOG_DIR": "{root}/logs with spaces"},
            "logs with spaces",
            "health",
        ),
        (
            'NM_LOG_DIR="{root}/logs with spaces"',
            {"NM_HOME": "{root}/config with spaces"},
            "logs with spaces",
            "health",
        ),
        # Only the deploy checkout defaults to the live log dir.
        (None, {}, ".neenmachine/logs", "startup_log"),
        ('NM_LOG_DIR="{root}/private', {}, None, "live_config"),
        ('NM_LOG_DIR="{root}/missing log"', {}, None, "startup_log"),
        (None, {}, None, "startup_log"),
    ),
)
def test_live_verify_cli_config(
    live_log,
    tmp_path,
    unhealthy_board,
    verifier_cli,
    dotenv_text,
    exports,
    receipt,
    failure,
):
    path, since, _ = live_log
    env = {key: value.format(root=tmp_path) for key, value in exports.items()}
    config_root = Path(env.get("NM_HOME", tmp_path))
    config_root.mkdir(exist_ok=True)
    if dotenv_text is not None:
        (config_root / ".env").write_text(dotenv_text.format(root=tmp_path) + "\n")
    if receipt is not None:
        log_dir = tmp_path / receipt
        log_dir.mkdir(parents=True)
        path.rename(log_dir / "board.log")

    origin, requests = unhealthy_board
    result = verifier_cli("--origin", origin, "--since", since.isoformat(), **env)
    # Reaching the synthetic health check proves the configured receipt was read.
    assert result.stderr == f"release check failed: {failure}\n"
    assert result.returncode == 1
    assert result.stdout == ""
    assert requests == (["/board/healthz"] if failure == "health" else [])


@pytest.mark.parametrize(
    ("args", "failure", "code"),
    (
        (
            ("--log", "/private/board.log", "--since", "2026-12-05T12:00:00"),
            "command_arguments (see --help)",
            2,
        ),
        (
            (
                "--origin",
                "http://127.0.0.1:1/private",
                "--since",
                "2026-12-05T12:00:00Z",
            ),
            "live_arguments",
            1,
        ),
        (
            ("--origin", "http://127.0.0.1:1", "--since", "2026-12-05T12:00:00+01:00"),
            "live_arguments",
            1,
        ),
        (
            ("--origin", "http://127.0.0.1:1", "--since", "2026-12-05T12:00:00"),
            "live_arguments",
            1,
        ),
    ),
)
def test_live_verify_cli_rejects_invalid_arguments(verifier_cli, args, failure, code):
    result = verifier_cli(*args)
    assert result.stderr == f"release check failed: {failure}\n"
    assert result.returncode == code
    assert result.stdout == ""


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
def test_live_verify_http_contract_and_presence_cleanup(live_log, failure, monkeypatch):
    driver = runpy.run_path(str(DRIVER))
    path, since, _ = live_log
    monkeypatch.setenv("NM_HOME", str(path.parent))
    monkeypatch.setenv("NM_LOG_DIR", str(path.parent))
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
            assert params["revision"] == "3"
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
            return await driver["_live_verify"](client, since)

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
