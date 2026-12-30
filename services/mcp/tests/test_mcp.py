import asyncio
import json
import shutil
import socket
import socketserver
import tempfile
import threading
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx2
import pytest
from nm_core import accounts
from nm_core.config import data_dir, log_dir
from nm_core.errors import SafeError
from nm_core.redaction import redact_secrets
from nm_svc_mcp import jobs, signals
from nm_svc_mcp import servers as definitions
from nm_svc_mcp import store as storage
from nm_svc_mcp.app import create_app
from nm_svc_mcp.gateway import exposed_name
from nm_svc_mcp.servers import Credential, Server

pytestmark = pytest.mark.anyio
API = "/mcp/api"
ADMIN = {"tailscale-user-login": "operator"}
VIA = {"x-nm-gateway": "1", "tailscale-user-login": "operator"}
TOKEN = "TOKEN-CANARY-7f3a9c"
ARG = "ARG-CANARY-51be"
RESULT = "RESULT-CANARY-c0de"
LONG = "a_tool_name_that_is_far_too_long_for_the_client_limit"


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Clock:
    now = 1_700_000_000.0

    def __call__(self):
        return self.now


class Fake:
    """A remote MCP server: bearer auth, session ids, JSON and SSE replies."""

    def __init__(self):
        self.inits = 0
        self.sessions = set()
        self.headers = []
        self.fail = None
        self.huge = False
        self.text = None
        self.raw = None
        self.accepted = {f"Bearer {TOKEN}"}
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_port}/mcp"

    def _handler(fake):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, status, message=None, kind="application/json", headers=()):
                body = message if isinstance(message, bytes) else b""
                if isinstance(message, dict):
                    body = json.dumps(message).encode()
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                for key, value in headers:
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                frame = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.headers.append(dict(self.headers))
                if self.headers.get("Authorization") not in fake.accepted:
                    return self.reply(401)
                if fake.fail:
                    return self.reply(fake.fail)
                method, id = frame.get("method"), frame.get("id")
                if method == "initialize":
                    fake.inits += 1
                    session = f"session-{fake.inits}"
                    fake.sessions.add(session)
                    result = {"protocolVersion": "2025-06-18", "capabilities": {}}
                    return self.reply(
                        200,
                        {"jsonrpc": "2.0", "id": id, "result": result},
                        headers=[("Mcp-Session-Id", session)],
                    )
                if self.headers.get("Mcp-Session-Id") not in fake.sessions:
                    return self.reply(404)
                if id is None:
                    return self.reply(202)
                if method == "tools/list":
                    if not frame["params"].get("cursor"):
                        tools = [
                            {
                                "name": "get_thing",
                                "description": "read",
                                "inputSchema": {"type": "object"},
                                "annotations": {"readOnlyHint": True},
                            },
                            {"name": "make_thing", "inputSchema": {"type": "object"}},
                        ]
                        result = {"tools": tools, "nextCursor": "page2"}
                    else:
                        tool = {"name": LONG, "inputSchema": {"type": "object"}}
                        result = {"tools": [tool]}
                    return self.reply(
                        200, {"jsonrpc": "2.0", "id": id, "result": result}
                    )
                if method == "tools/call":
                    if frame["params"]["name"] == "echo_token":
                        error = {"code": -32000, "message": f"bad {TOKEN}"}
                        return self.reply(
                            200, {"jsonrpc": "2.0", "id": id, "error": error}
                        )
                    if fake.raw is not None:
                        raw = fake.raw.replace(b"$ID", str(id).encode())
                        return self.reply(200, raw, "text/event-stream")
                    text = fake.text or RESULT * (300_000 if fake.huge else 1)
                    result = {"content": [{"type": "text", "text": text}]}
                    events = [
                        {"jsonrpc": "2.0", "method": "notifications/progress"},
                        {"jsonrpc": "2.0", "id": id, "result": result},
                    ]
                    body = "".join(
                        f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events
                    )
                    return self.reply(200, body.encode(), "text/event-stream")
                return self.reply(400)

        return Handler


class Activity:
    """A stand-in activity ingest: records each posted event, or hangs."""

    def __init__(self):
        self.events = []
        self.hang = threading.Event()  # set: hold every request until released
        self.release = threading.Event()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_port}/activity/api/events"

    def _handler(activity):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if activity.hang.is_set():
                    activity.release.wait(10)
                event = json.loads(body)
                # Activity's own ingest check: refuse a secret-looking text.
                texts = [str(v) for v in event.values() if v is not None]
                if any(redact_secrets(t) != t for t in texts):
                    self.send_response(422)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                activity.events.append(event)
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        return Handler


@pytest.fixture(autouse=True)
def activity(monkeypatch):
    """Every gateway in these tests posts signals here, never to a live service."""
    stand_in = Activity()
    monkeypatch.setattr(signals, "activity_url", lambda: stand_in.url)
    try:
        yield stand_in
    finally:
        stand_in.release.set()
        stand_in.server.shutdown()
        stand_in.server.server_close()


async def posted(client):
    """Wait for the gateway's signal tasks to settle."""
    tasks = client.app.state.gateway.signals.tasks
    await asyncio.wait_for(asyncio.gather(*tasks), 10)


@pytest.fixture
def env(monkeypatch, tmp_path, broker_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NM_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("NM_ADMIN_LOGIN", "operator")
    monkeypatch.delenv("NM_ALLOWED_LOGINS", raising=False)


@pytest.fixture
def fake():
    server = Fake()
    server.thread.start()
    try:
        yield server
    finally:
        server.server.shutdown()
        server.server.server_close()


def closed_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@asynccontextmanager
async def gateway(fake, clock=None):
    """`fake` takes its token from a stand-in broker with one GitHub account."""
    broker = StandInBroker(
        accounts.socket_path(), [conn("g1", "Gh", provider="github")], {"g1": [TOKEN]}
    )
    servers = {
        "fake": Server("fake", fake.url, 5.0, Credential("github")),
        "down": Server("down", f"http://127.0.0.1:{closed_port()}/mcp", 5.0, None),
    }
    app = create_app(storage.Store(clock or Clock()), (servers, {"bad": "invalid"}))
    try:
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            await app.state.gateway.refresh()
            client.app = app
            client.seen = []
            client.broker = broker
            yield client
    finally:
        broker.close()


def revoke_token(client, value=None):
    """The broker stops answering for `fake` (no value) or answers `value`."""
    client.broker.tokens["g1"] = [value] if value else []
    accounts._cache.clear()


async def request(client, method, path, status=200, **kwargs):
    response = await client.request(method, path, **kwargs)
    client.seen.append(response.text)
    assert response.status_code == status, response.text
    return response.json() if response.content else None


async def enroll(client, name="laptop", *, loopback=False):
    created = await request(
        client,
        "POST",
        f"{API}/admin/clients",
        201,
        headers=ADMIN,
        json={"name": name, "loopback": loopback},
    )
    via = {} if loopback else VIA
    body = await request(
        client,
        "POST",
        f"{API}/enroll",
        201,
        headers=via,
        json={"code": created["code"], "name": name},
    )
    return created, {"authorization": f"Bearer {body['key']}", **via}


async def rpc(client, headers, method, params=None, status=200):
    frame = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    response = await client.post(f"{API}/mcp", headers=headers, json=frame)
    client.seen.append(response.text)
    assert response.status_code == status, response.text
    return response.json()["result"] if status == 200 else None


def names(result):
    return [tool["name"] for tool in result["tools"]]


def error(result):
    assert result["isError"] is True
    return json.loads(result["content"][0]["text"])["error"]


async def test_admin_routes_need_the_admin_login(env, fake, monkeypatch):
    async with gateway(fake) as client:
        for headers in ({}, {"tailscale-user-login": "Operator"}):
            for method, path in (
                ("GET", "/servers"),
                ("POST", "/refresh"),
                ("GET", "/clients"),
                ("POST", "/clients"),
                ("GET", "/calls"),
            ):
                body = await request(
                    client, method, f"{API}/admin{path}", 403, headers=headers
                )
                assert body == {"code": "forbidden"}
        monkeypatch.delenv("NM_ADMIN_LOGIN")
        await request(client, "GET", f"{API}/admin/clients", 403, headers=ADMIN)


async def test_enrollment_code_is_single_use_and_expires(env, fake):
    clock = Clock()
    async with gateway(fake, clock) as client:
        created = await request(
            client,
            "POST",
            f"{API}/admin/clients",
            201,
            headers=ADMIN,
            json={"name": "a"},
        )
        attempt = {"code": created["code"], "name": "a"}
        wrong = {**attempt, "name": "b"}
        await request(client, "POST", f"{API}/enroll", 401, headers=VIA, json=wrong)
        await request(client, "POST", f"{API}/enroll", 201, headers=VIA, json=attempt)
        await request(client, "POST", f"{API}/enroll", 401, headers=VIA, json=attempt)
        code = await request(
            client,
            "POST",
            f"{API}/admin/clients/{created['id']}/code",
            201,
            headers=ADMIN,
        )
        clock.now += storage.CODE_TTL + 1
        late = {"code": code["code"], "name": "a"}
        await request(client, "POST", f"{API}/enroll", 401, headers=VIA, json=late)


async def test_keys_logins_loopback_and_revocation(env, fake):
    async with gateway(fake) as client:
        await rpc(client, {}, "tools/list", status=401)
        bad = {"authorization": "Bearer " + "x" * 43}
        await rpc(client, bad, "tools/list", status=401)

        laptop, headers = await enroll(client, "laptop")
        assert names(await rpc(client, headers, "tools/list"))
        other = {**headers, "tailscale-user-login": "someone-else"}
        await rpc(client, other, "tools/list", status=401)
        direct = {"authorization": headers["authorization"]}
        await rpc(client, direct, "tools/list", status=401)

        agent, local = await enroll(client, "agent", loopback=True)
        assert names(await rpc(client, local, "tools/list"))
        await rpc(client, {**local, "x-nm-gateway": "1"}, "tools/list", status=401)
        # A loopback client cannot enroll through Caddy either.
        code = await request(
            client,
            "POST",
            f"{API}/admin/clients/{agent['id']}/code",
            201,
            headers=ADMIN,
        )
        through = {"code": code["code"], "name": "agent"}
        await request(
            client,
            "POST",
            f"{API}/enroll",
            401,
            headers={"x-nm-gateway": "1"},
            json=through,
        )

        await request(
            client, "DELETE", f"{API}/admin/clients/{laptop['id']}", headers=ADMIN
        )
        await rpc(client, headers, "tools/list", status=401)
        assert names(await rpc(client, local, "tools/list"))


async def test_default_grant_is_everything_and_narrowing_limits(env, fake):
    async with gateway(fake) as client:
        created, headers = await enroll(client)
        assert created["grants"] == {"*": "write"}
        expected = ["fake__get_thing", "fake__make_thing", exposed_name("fake", LONG)]
        assert names(await rpc(client, headers, "tools/list")) == expected

        grants = f"{API}/admin/clients/{created['id']}/grants"
        narrow = {"grants": {"fake": "read"}}
        await request(client, "PUT", grants, headers=ADMIN, json=narrow)
        assert names(await rpc(client, headers, "tools/list")) == ["fake__get_thing"]
        result = await rpc(client, headers, "tools/call", {"name": "fake__make_thing"})
        assert error(result) == "not_granted"
        result = await rpc(client, headers, "tools/call", {"name": "fake__get_thing"})
        assert result["content"][0]["text"] == RESULT

        elsewhere = {"grants": {}}
        await request(client, "PUT", grants, headers=ADMIN, json=elsewhere)
        assert names(await rpc(client, headers, "tools/list")) == []


async def test_list_and_call_through_the_upstream(env, fake):
    async with gateway(fake) as client:
        _, headers = await enroll(client)
        init = await rpc(
            client, headers, "initialize", {"protocolVersion": "2025-11-25"}
        )
        assert init["protocolVersion"] == "2025-11-25"
        # An unknown version gets the latest supported one.
        init = await rpc(client, headers, "initialize", {"protocolVersion": "1999"})
        assert init["protocolVersion"] == "2025-11-25"
        # A client's response frame is accepted with no reply.
        frame = {"jsonrpc": "2.0", "id": 7, "result": {}}
        response = await client.post(f"{API}/mcp", headers=headers, json=frame)
        assert response.status_code == 202
        listed = await rpc(client, headers, "tools/list")
        assert listed["tools"][0] == {
            "name": "fake__get_thing",
            "description": "read",
            "inputSchema": {"type": "object"},
            "annotations": {"readOnlyHint": True},
        }
        health = (await client.get("/mcp/healthz")).json()
        assert health["servers"]["fake"] == {
            "state": "ready",
            "tools": 3,
            "credential": "broker",
            "accounts": 1,
        }
        assert health["servers"]["down"]["state"] == "server_unavailable"
        assert health["servers"]["bad"]["state"] == "invalid"

        # The SSE reply is read to the message with the request id.
        call = {"name": "fake__get_thing", "arguments": {"q": 1}}
        result = await rpc(client, headers, "tools/call", call)
        assert result == {"content": [{"type": "text", "text": RESULT}]}
        # A forgotten upstream session is renewed once, then the call succeeds.
        before = fake.inits
        fake.sessions.clear()
        result = await rpc(client, headers, "tools/call", call)
        assert result["content"][0]["text"] == RESULT
        assert fake.inits == before + 1
        # The client's key is never forwarded; the credential is injected.
        assert all(h["Authorization"] == f"Bearer {TOKEN}" for h in fake.headers)

        result = await rpc(client, headers, "tools/call", {"name": "down__x"})
        assert error(result) == "unknown_tool"
        assert (await client.get(f"{API}/mcp", headers=headers)).status_code == 405
        huge = b" " * (1024 * 1024 + 1)
        response = await client.post(f"{API}/mcp", headers=headers, content=huge)
        assert response.status_code == 413


async def test_tools_list_survives_an_unreachable_upstream(env, fake):
    async with gateway(fake) as client:
        _, headers = await enroll(client)
        fake.fail = 503
        states = await client.app.state.gateway.refresh()
        assert states == {"fake": "server_unavailable", "down": "server_unavailable"}
        # The last good catalog stays; tools/list never waits on an upstream.
        assert len(names(await rpc(client, headers, "tools/list"))) == 3
        result = await rpc(client, headers, "tools/call", {"name": "fake__get_thing"})
        assert error(result) == "server_unavailable"
        with pytest.raises(SafeError, match="fake=server_unavailable"):
            await asyncio.to_thread(jobs.refresh_catalog)


async def test_audit_and_logs_hold_no_arguments_results_or_credentials(env, fake):
    async with gateway(fake) as client:
        _, headers = await enroll(client)
        call = {"name": "fake__get_thing", "arguments": {"q": ARG}}
        assert RESULT in json.dumps(await rpc(client, headers, "tools/call", call))
        result = await rpc(client, headers, "tools/call", {"name": "fake__make_thing"})
        assert RESULT in json.dumps(result)
        # An upstream error that echoes the credential is scrubbed.
        entry = {"name": "fake__echo_token", "upstream": "echo_token"}
        client.app.state.gateway.store.save_catalog(
            "fake", [{**entry, "class": "write", "definition": {}}]
        )
        result = await rpc(client, headers, "tools/call", {"name": "fake__echo_token"})
        assert error(result) == "upstream_error"
        revoke_token(client)
        result = await rpc(client, headers, "tools/call", {"name": "fake__echo_token"})
        assert error(result) == "credential_unavailable"
        calls = await request(client, "GET", f"{API}/admin/calls", headers=ADMIN)
        rows = calls["calls"]
        assert [c["outcome"] for c in rows] == [
            "credential_unavailable",
            "upstream_error",
            "ok",
            "ok",
        ]
        assert [c["class"] for c in rows[2:]] == ["write", "read"]
        assert rows[-1]["bytes_in"] == len(json.dumps({"q": ARG}).replace(" ", ""))
    stored = b"".join(
        p.read_bytes() for p in (data_dir() / "mcp").iterdir() if p.is_file()
    )
    logs = b"".join(p.read_bytes() for p in Path(log_dir()).iterdir() if p.is_file())
    assert b"call server=fake outcome=ok" in logs
    for canary in (ARG, RESULT, TOKEN):
        assert canary.encode() not in stored, canary
        assert canary.encode() not in logs, canary
    assert not any(TOKEN in text for text in client.seen)


async def test_plain_tools_and_call_share_grants_and_audit(env, fake):
    async with gateway(fake) as client:
        created, headers = await enroll(client)
        await request(client, "GET", f"{API}/tools", 401)
        await request(client, "POST", f"{API}/call", 401, json={})
        listed = await request(client, "GET", f"{API}/tools", headers=headers)
        assert [(t["server"], t["name"], t["class"]) for t in listed["tools"]] == [
            ("fake", "get_thing", "read"),
            ("fake", "make_thing", "write"),
            ("fake", LONG, "write"),
        ]
        assert listed["tools"][0]["description"] == "read"
        assert listed["tools"][0]["input_schema"] == {"type": "object"}
        only = await request(client, "GET", f"{API}/tools?server=down", headers=headers)
        assert only == {"tools": []}

        call = {"server": "fake", "tool": "get_thing", "arguments": {"q": ARG}}
        body = await request(client, "POST", f"{API}/call", headers=headers, json=call)
        assert body == {
            "content": [{"type": "text", "text": RESULT}],
            "structured_content": None,
            "is_error": False,
        }
        # The long tool is called by its upstream name, not its short MCP name.
        long = {"server": "fake", "tool": LONG}
        await request(client, "POST", f"{API}/call", headers=headers, json=long)
        missing = {"server": "fake", "tool": "nope"}
        body = await request(
            client, "POST", f"{API}/call", 404, headers=headers, json=missing
        )
        assert body["error"] == "unknown_tool" and body["hint"]
        bad = {**call, "arguments": [1]}
        await request(client, "POST", f"{API}/call", 422, headers=headers, json=bad)

        grants = f"{API}/admin/clients/{created['id']}/grants"
        narrow = {"grants": {"fake": "read"}}
        await request(client, "PUT", grants, headers=ADMIN, json=narrow)
        listed = await request(client, "GET", f"{API}/tools", headers=headers)
        assert [t["name"] for t in listed["tools"]] == ["get_thing"]
        write = {"server": "fake", "tool": "make_thing"}
        body = await request(
            client, "POST", f"{API}/call", 403, headers=headers, json=write
        )
        assert body == {
            "error": "not_granted",
            "server": "fake",
            "tool": "make_thing",
            "hint": "This client has no grant for this tool.",
        }

        rows = (await request(client, "GET", f"{API}/admin/calls", headers=ADMIN))[
            "calls"
        ]
        assert [(r["tool"], r["class"], r["outcome"]) for r in rows] == [
            ("make_thing", "write", "not_granted"),
            ("nope", "unknown", "unknown_tool"),
            (LONG, "write", "ok"),
            ("get_thing", "read", "ok"),
        ]
        assert rows[-1]["bytes_in"] == len(json.dumps({"q": ARG}).replace(" ", ""))
    stored = b"".join(
        p.read_bytes() for p in (data_dir() / "mcp").iterdir() if p.is_file()
    )
    assert ARG.encode() not in stored and RESULT.encode() not in stored


async def test_unknown_tool_audit_rows_name_the_tool_like_resolved_rows(env, fake):
    async with gateway(fake) as client:
        _, headers = await enroll(client)
        for name in ("fake__nope", "elsewhere__x", "fake_tool"):
            result = await rpc(client, headers, "tools/call", {"name": name})
            assert error(result) == "unknown_tool"
        rows = (await request(client, "GET", f"{API}/admin/calls", headers=ADMIN))[
            "calls"
        ]
        # A known server's prefix goes, as on resolved rows; anything else stays as sent.
        assert [(r["server"], r["tool"]) for r in rows] == [
            ("fake_tool", "fake_tool"),
            ("elsewhere", "elsewhere__x"),
            ("fake", "nope"),
        ]


async def test_result_cap(env, fake):
    async with gateway(fake) as client:
        _, headers = await enroll(client)
        fake.huge = True
        result = await rpc(client, headers, "tools/call", {"name": "fake__get_thing"})
        assert error(result) == "result_too_large"
        # An SSE stream over the cap with no line end is refused while it streams.
        fake.raw = b"data: " + b"x" * (4 * 1024 * 1024 + 1)
        result = await rpc(client, headers, "tools/call", {"name": "fake__get_thing"})
        assert error(result) == "result_too_large"


async def test_sse_keeps_unicode_line_separators_inside_json(env, fake):
    async with gateway(fake) as client:
        _, headers = await enroll(client)
        # Raw U+2028, U+0085, and other str.splitlines breaks are valid inside
        # JSON strings; only CR, LF, and CRLF end an SSE line.
        fake.text = "a\u2028b\u0085c\u2029d\x0be\x0cf\x1cg\x1eh"
        result = await rpc(client, headers, "tools/call", {"name": "fake__get_thing"})
        assert result == {"content": [{"type": "text", "text": fake.text}]}
        # CRLF and a lone CR end lines too.
        reply = b'{"jsonrpc": "2.0", "id": $ID, "result": {"content": []}}'
        for end in (b"\r\n", b"\r"):
            fake.raw = b"event: message" + end + b"data: " + reply + end + end
            result = await rpc(
                client, headers, "tools/call", {"name": "fake__get_thing"}
            )
            assert result == {"content": []}, end


async def test_any_upstream_failure_is_an_audited_upstream_error(env, fake):
    async with gateway(fake) as client:
        _, headers = await enroll(client)
        # Deep nesting makes the JSON parser raise RecursionError, not ValueError.
        fake.raw = b"data: " + b"[" * 100_000 + b"\n\n"
        result = await rpc(client, headers, "tools/call", {"name": "fake__get_thing"})
        assert error(result) == "upstream_error"
        calls = await request(client, "GET", f"{API}/admin/calls", headers=ADMIN)
        assert [c["outcome"] for c in calls["calls"]] == ["upstream_error"]


def test_long_names_are_short_and_deterministic():
    name = exposed_name("github", LONG)
    assert len(name) == 48 and name == exposed_name("github", LONG)
    assert name.startswith("github__a_tool")
    assert name != exposed_name("github", LONG + "x")
    assert exposed_name("github", "get_me") == "github__get_me"


def test_shipped_server_definitions_are_valid():
    valid, invalid = definitions.load()
    assert not invalid
    assert {"github", "linear", "exa", "slack", "gmail", "calendar", "drive"} <= (
        valid.keys()
    )
    manifest = (Path(definitions.__file__).parents[2] / "service.toml").read_text()
    for server in valid.values():
        assert server.url.startswith("https://")
    assert valid["linear"].credential.provider == "linear"
    assert valid["github"].credential.provider == "github"
    assert valid["slack"].credential.provider == "slack"
    for name in ("gmail", "calendar", "drive"):
        assert valid[name].credential.provider == "google"
    assert "LINEAR_API_KEY" not in manifest


def test_sse_crlf_split_across_chunks_is_one_line_end():
    from nm_svc_mcp.upstream import _lines

    buffer, out = bytearray(), []
    for chunk in (b"data: 1\r", b"\ndata: 2\r", b"\r\n", b"tail"):
        buffer += chunk
        out += _lines(buffer, False)
    out += _lines(buffer, True)
    assert out == ["data: 1", "data: 2", "", "tail", ""]


# The accounts broker seam (NM-306 S6a).

LIN = Credential("linear")


def conn(ident, label, provider="linear", status="connected"):
    return {"id": ident, "provider": provider, "account": label, "status": status}


def test_broker_definitions_expand_one_server_per_account():
    lin = Server("linear", "https://x.test/mcp", 5.0, LIN)
    plain = Server("github", "https://y.test/mcp", 5.0, None)
    defs = {"linear": lin, "github": plain}
    # One account keeps the definition name; other providers and states are ignored.
    one = definitions.expand(
        defs,
        [
            conn("c1", "Acme Corp"),
            conn("c2", "Old", status="disconnected"),
            conn("c3", "Gh", provider="github"),
        ],
    )
    assert sorted(one) == ["github", "linear"]
    assert (one["linear"].account, one["linear"].label) == ("c1", "Acme Corp")
    # Several: `<name>_<slug>`, the slug lowercased to [a-z0-9], at most 11 long.
    two = definitions.expand(
        defs, [conn("c1", "Acme Corp"), conn("c2", "Very-Long Workspace")]
    )
    assert sorted(two) == ["github", "linear_acmecorp", "linear_verylongwor"]
    assert two["linear_acmecorp"].account == "c1"
    # A collision (or an empty slug) gets a deterministic 4-hex tag of the id.
    clash = [
        conn("c1", "Acme!"),
        conn("c2", "acme"),
        conn("c3", "Évé"),
        conn("c4", "!!"),
    ]
    named = definitions.expand(defs, clash)
    assert named == definitions.expand(defs, list(reversed(clash)))
    tagged = sorted(n for n in named if n.startswith("linear_acme"))
    assert len(tagged) == 2 and all(len(n) == len("linear_acme") + 4 for n in tagged)
    assert "linear_v" in named and len(named) == 5
    assert all(definitions.SERVER.match(n) and "__" not in n for n in named)
    # No account: one server with no account. Broker unreadable: keep the last.
    assert definitions.expand(defs, [])["linear"].account is None
    assert definitions.expand(defs, None, two) == two
    assert definitions.expand(defs, None)["linear"].account is None


class StandInBroker:
    """The accounts broker on a unix socket: connections and a token per account."""

    def __init__(self, path, connections, tokens):
        self.connections = connections
        self.tokens = tokens  # connection id -> list of tokens, served in order
        self.requests = []
        broker = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def do_GET(self):
                self.reply(200, {"key": "ok", "connections": broker.connections})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                broker.requests.append(body)
                queue = broker.tokens.get(body.get("account"))
                if not queue:
                    return self.reply(404, {"error": "not_connected"})
                value = queue.pop(0) if len(queue) > 1 else queue[0]
                self.reply(
                    200,
                    {
                        "access_token": value,
                        "expires_at": None,
                        "scopes": [],
                        "account": body["account"],
                    },
                )

            def reply(self, status, payload):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = socketserver.ThreadingUnixStreamServer(str(path), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def broker_path(monkeypatch):
    root = Path(tempfile.mkdtemp(prefix="nm-mcp-broker-"))
    monkeypatch.setattr(accounts, "socket_path", lambda **_: root / "broker.sock")
    accounts._cache.clear()
    try:
        yield root / "broker.sock"
    finally:
        accounts._cache.clear()
        shutil.rmtree(root, ignore_errors=True)


@asynccontextmanager
async def brokered(fake, broker_path, connections, tokens):
    broker = StandInBroker(broker_path, connections, tokens)
    fake.accepted.add(None)  # `fake` takes no credential here
    servers = {
        "fake": Server("fake", fake.url, 5.0, None),
        "lin": Server("lin", fake.url, 5.0, LIN),
    }
    app = create_app(storage.Store(Clock()), (servers, {}))
    try:
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            client.app = app
            client.seen = []
            client.broker = broker
            yield client
    finally:
        broker.close()


async def test_broker_tokens_name_their_account_and_failures_stay_per_server(
    env, fake, broker_path
):
    two = [conn("c1", "Alpha"), conn("c2", "Beta")]
    tokens = {"c1": ["LIN-ONE"], "c2": ["LIN-TWO"]}
    fake.accepted |= {"Bearer LIN-ONE", "Bearer LIN-TWO"}
    async with brokered(fake, broker_path, two, tokens) as client:
        states = await client.app.state.gateway.refresh()
        assert states == {"fake": "ready", "lin_alpha": "ready", "lin_beta": "ready"}
        # Every token request names one account: never ambiguous_account.
        assert {r["account"] for r in client.broker.requests} == {"c1", "c2"}
        assert {(r["client"], r["purpose"]) for r in client.broker.requests} == {
            ("mcp-gateway", "write")
        }
        _, headers = await enroll(client)
        listed = names(await rpc(client, headers, "tools/list"))
        assert "lin_alpha__get_thing" in listed and "lin_beta__get_thing" in listed
        fake.headers.clear()
        call = {"name": "lin_beta__get_thing"}
        assert RESULT in json.dumps(await rpc(client, headers, "tools/call", call))
        assert {h["Authorization"] for h in fake.headers} == {"Bearer LIN-TWO"}
        health = (await client.get("/mcp/healthz")).json()["servers"]
        assert health["lin"] == {
            "state": "ready",
            "tools": 6,
            "credential": "broker",
            "accounts": 2,
        }
        assert "Alpha" not in json.dumps(health) and "alpha" not in json.dumps(health)
        admin = await request(client, "GET", f"{API}/admin/servers", headers=ADMIN)
        assert admin["servers"]["lin_alpha"]["account"] == "Alpha"

        # The broker goes away: only the broker-backed servers fail, with no secret.
        client.broker.close()
        accounts._cache.clear()
        states = await client.app.state.gateway.refresh()
        assert states == {
            "fake": "ready",
            "lin_alpha": "credential_unavailable",
            "lin_beta": "credential_unavailable",
        }
        result = await rpc(client, headers, "tools/call", call)
        assert error(result) == "credential_unavailable"
        ok = await rpc(client, headers, "tools/call", {"name": "fake__get_thing"})
        assert RESULT in json.dumps(ok)
        assert not any("LIN-" in text for text in client.seen)


async def test_upstream_401_forgets_the_broker_token_and_retries_once(
    env, fake, broker_path
):
    tokens = {"c1": ["LIN-STALE", "LIN-FRESH"]}
    fake.accepted.add("Bearer LIN-FRESH")
    async with brokered(fake, broker_path, [conn("c1", "Alpha")], tokens) as client:
        # The catalog build gets 401 with the stale token, forgets it, and retries.
        assert (await client.app.state.gateway.refresh())["lin"] == "ready"
        assert [r["account"] for r in client.broker.requests] == ["c1", "c1"]
        _, headers = await enroll(client)
        # A token the upstream keeps refusing: one retry, then credential_unavailable.
        fake.accepted.discard("Bearer LIN-FRESH")
        tokens["c1"] = ["LIN-STALE"]
        before = len(client.broker.requests)
        result = await rpc(client, headers, "tools/call", {"name": "lin__get_thing"})
        assert error(result) == "credential_unavailable"
        assert len(client.broker.requests) == before + 1


async def test_a_definition_grant_holds_whatever_accounts_come_and_go(
    env, fake, broker_path
):
    alpha, beta = conn("c1", "Alpha"), conn("c2", "Beta")
    steps = [  # 1 -> 2 -> 1 (another) -> 3 sharing one label
        [alpha],
        [alpha, beta],
        [beta],
        [alpha, conn("c2", "Alpha"), conn("c3", "Alpha")],
    ]
    tokens = {c: [f"LIN-{c}"] for c in ("c1", "c2", "c3")}
    fake.accepted |= {f"Bearer LIN-{c}" for c in tokens}
    async with brokered(fake, broker_path, steps[0], tokens) as client:
        gateway = client.app.state.gateway
        await gateway.refresh()
        created, headers = await enroll(client)
        grants = f"{API}/admin/clients/{created['id']}/grants"
        narrow = {"grants": {"*": "write", "lin": "read"}}
        await request(client, "PUT", grants, headers=ADMIN, json=narrow)
        for step, connections in enumerate(steps):
            client.broker.connections = connections
            await gateway.refresh()
            lins = [n for n, s in gateway.servers.items() if s.definition == "lin"]
            assert len(lins) == len(connections), step
            for server in lins:
                call = {"name": f"{server}__make_thing"}
                result = await rpc(client, headers, "tools/call", call)
                assert error(result) == "not_granted", (step, server)
                call = {"name": f"{server}__get_thing"}
                result = await rpc(client, headers, "tools/call", call)
                assert RESULT in json.dumps(result), (step, server)
            call = {"name": "fake__make_thing"}
            assert RESULT in json.dumps(await rpc(client, headers, "tools/call", call))
        # Only `*` and definition names: an expanded or unknown name is refused.
        for key in ("lin_alpha", "lin_a1b2", "nope"):
            body = {"grants": {"*": "write", key: "read"}}
            await request(client, "PUT", grants, 422, headers=ADMIN, json=body)
        listed = await request(client, "GET", f"{API}/admin/clients", headers=ADMIN)
        assert listed["clients"][0]["grants"] == {"*": "write", "lin": "read"}


def test_stored_account_grants_fold_into_definitions_without_widening(env):
    store = storage.Store(Clock())
    store.initialize()
    cases = [
        # (stored grants, grants after the fold)
        ({"*": "write", "lin_acme": "read"}, {"*": "write", "lin": "read"}),
        ({"*": "read", "lin_acme": "write"}, {"*": "read"}),
        ({"lin_acme": "read"}, {}),
        (
            {"*": "write", "lin_a": "write", "lin_b": "read"},
            {"*": "write", "lin": "read"},
        ),
        ({"lin": "write", "lin_a": "read"}, {"lin": "read"}),
        ({"*": "read", "lin": "read", "lin_a": "write"}, {"*": "read", "lin": "read"}),
        ({"*": "write", "fake": "read"}, {"*": "write", "fake": "read"}),
    ]
    ids = []
    for n, (stored, _) in enumerate(cases):
        client = store.create_client(f"c{n}", False)
        store.set_grants(client["id"], stored)
        ids.append(client["id"])
    for _ in range(2):  # every start folds; the second finds nothing to do
        store.initialize()
        for client_id, (stored, folded) in zip(ids, cases, strict=True):
            assert store.client(client_id)["grants"] == folded, stored


async def test_a_broker_that_starts_late_is_picked_up_without_a_refresh(
    env, fake, broker_path, monkeypatch
):
    from nm_svc_mcp import credentials
    from nm_svc_mcp import gateway as core

    monkeypatch.setattr(core, "RETRY_FIRST", 0.01)
    real, reads = credentials.connections, []

    def connections():
        reads.append(len(reads))
        return None if len(reads) <= 2 else real()

    monkeypatch.setattr(credentials, "connections", connections)
    fake.accepted.add("Bearer LIN-ONE")
    one = [conn("c1", "Alpha")]
    async with brokered(fake, broker_path, one, {"c1": ["LIN-ONE"]}) as client:
        gateway = client.app.state.gateway

        async def expanded():
            while gateway.servers["lin"].account is None or gateway.retrying:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(expanded(), 10)
        assert len(reads) == 3 and gateway.broker_read
        _, headers = await enroll(client)
        result = await rpc(client, headers, "tools/call", {"name": "lin__get_thing"})
        assert RESULT in json.dumps(result)


async def test_refused_keys_post_one_content_free_event_per_client_per_hour(
    env, fake, activity
):
    clock = Clock()
    async with gateway(fake, clock) as client:
        laptop, headers = await enroll(client)
        key = headers["authorization"][7:]
        stranger = {**VIA, "authorization": "Bearer " + "k" * 43}
        for _ in range(3):
            await rpc(client, stranger, "tools/list", status=401)
        # A known key with the wrong login is not a refused key: no event.
        await rpc(
            client, {**headers, "tailscale-user-login": "x"}, "tools/list", status=401
        )
        await request(
            client, "DELETE", f"{API}/admin/clients/{laptop['id']}", headers=ADMIN
        )
        for _ in range(3):
            await rpc(client, headers, "tools/list", status=401)
            await request(client, "GET", f"{API}/tools", 401, headers=headers)
        await posted(client)
        scopes = [(e["kind"], e["scope"]) for e in activity.events]
        assert scopes == [("key_refused", None), ("key_refused", laptop["id"])]
        clock.now += 3600
        await rpc(client, headers, "tools/list", status=401)
        await rpc(client, stranger, "tools/list", status=401)
        await posted(client)
        assert len(activity.events) == 4
        ids = [e["external_id"] for e in activity.events]
        assert len(set(ids)) == 4 and ids[0].startswith("key_refused/unknown/")
        text = json.dumps(activity.events)
        for canary in (key, "k" * 43, storage.digest(key).hex(), "operator"):
            assert canary not in text
        assert all(e["extra"] == {} and e["source"] == "mcp" for e in activity.events)


async def test_credential_failures_post_one_event_per_definition_per_hour(
    env, fake, broker_path, activity
):
    tokens = {"c1": ["LIN-ONE"], "c2": ["LIN-TWO"]}
    fake.accepted |= {"Bearer LIN-ONE", "Bearer LIN-TWO"}
    two = [conn("c1", "Alpha"), conn("c2", "Beta")]
    async with brokered(fake, broker_path, two, tokens) as client:
        await client.app.state.gateway.refresh()
        _, headers = await enroll(client)
        assert activity.events == []
        # Both accounts' tokens now fail: 401, one retry, credential_unavailable.
        fake.accepted -= {"Bearer LIN-ONE", "Bearer LIN-TWO"}
        for name in ("lin_alpha__get_thing", "lin_beta__get_thing") * 2:
            result = await rpc(client, headers, "tools/call", {"name": name})
            assert error(result) == "credential_unavailable"
        await posted(client)
        assert [(e["kind"], e["scope"]) for e in activity.events] == [
            ("credential_failed", "lin")
        ]
        assert activity.events[0]["external_id"].startswith("credential_failed/lin/")
        text = json.dumps(activity.events)
        for canary in ("Alpha", "alpha", "Beta", "beta", "LIN-ONE", "LIN-TWO"):
            assert canary not in text


async def test_a_provider_with_no_connected_account_posts_no_credential_event(
    env, fake, broker_path, activity
):
    async with brokered(fake, broker_path, [], {}) as client:
        await client.app.state.gateway.refresh()
        states = client.app.state.gateway.states()
        assert states["lin"]["state"] == "credential_unavailable"
        await posted(client)
        assert activity.events == []


async def test_a_down_or_hanging_activity_never_changes_or_holds_a_call(
    env, fake, activity, monkeypatch
):
    async with gateway(fake) as client:
        _, headers = await enroll(client)
        stranger = {**VIA, "authorization": "Bearer " + "k" * 43}
        revoke_token(client, "WRONG-TOKEN-1234")
        call = {"name": "fake__get_thing"}
        expected = await rpc(client, headers, "tools/call", call)
        assert error(expected) == "credential_unavailable"

        # Hanging: the refused request and the failing call answer at once.
        client.app.state.gateway.signals.sent.clear()
        activity.hang.set()
        started = asyncio.get_running_loop().time()
        await rpc(client, stranger, "tools/list", status=401)
        assert await rpc(client, headers, "tools/call", call) == expected
        assert asyncio.get_running_loop().time() - started < 2
        activity.release.set()
        await posted(client)

        # Down: same results, and the failure is only logged.
        client.app.state.gateway.signals.sent.clear()
        port = closed_port()
        monkeypatch.setattr(
            signals, "activity_url", lambda: f"http://127.0.0.1:{port}/"
        )
        await rpc(client, stranger, "tools/list", status=401)
        assert await rpc(client, headers, "tools/call", call) == expected
        await posted(client)
