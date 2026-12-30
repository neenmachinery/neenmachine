"""NM-260 M2: the engine MCP servers API and the private mcp.env file."""

import asyncio
import logging
import os
from contextlib import asynccontextmanager

import httpx2
import pytest
from fastapi import FastAPI
from nm_core.agent import FEATURES, MCP_AUTH_REMOTE
from nm_platform import mcp_env
from nm_svc_agent import mcp_servers
from nm_svc_agent.main_api import LoginCallback, router
from nm_svc_agent.zeta_client import Client, Problem, Rejected, Unavailable

REVISION = "a" * 64
SECRET = "sk-live-0123456789"


class Engine:
    """Stands in for mcp_servers' engine calls: records what would reach zeta."""

    def __init__(self, monkeypatch):
        self.writes = []
        self.actions = []
        monkeypatch.setattr(mcp_servers, "write", self.write)
        monkeypatch.setattr(mcp_servers, "run_test", self.action("test"))
        monkeypatch.setattr(mcp_servers, "logout", self.action("logout"))

    async def write(self, _path, method, revision, mutation):
        self.writes.append((method, revision, mutation))
        return {"revision": REVISION, "servers": [], "restart": {}}

    def action(self, kind):
        async def act(_path, name, _revision):
            self.actions.append((kind, name))
            return {}

        return act


@pytest.fixture
def engine(monkeypatch):
    return Engine(monkeypatch)


def post(path, body):
    async def run():
        app = FastAPI()
        app.include_router(router)
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://t") as c:
            return await asyncio.wait_for(c.post("/agent/api" + path, json=body), 10)

    return asyncio.run(run())


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/mcp-servers", {"name": "nm", "command": "x"}),
        ("/mcp-servers", {"name": "NM", "url": "https://example.invalid/mcp"}),
        ("/mcp-servers/nm/enabled", {"enabled": False}),
        ("/mcp-servers/nm/remove", {}),
        ("/mcp-servers/nm/test", {}),
        ("/mcp-servers/nm/logout", {}),
    ],
)
def test_every_write_naming_nm_is_refused_before_the_engine(engine, path, body):
    response = post(path, {"revision": REVISION, **body})
    assert response.status_code == 403
    assert response.json()["code"] == "reserved"
    assert not engine.writes and not engine.actions, "a reserved write reached zeta"


@pytest.mark.parametrize(
    "server",
    [
        {"command": "srv", "env": {"API_KEY": SECRET}},
        {"command": "srv", "env": {"API_KEY": f"${{API_KEY}}{SECRET}"}},
        {"command": "srv", "env": {"API_KEY": "${api_key}"}},
        {"url": "https://example.invalid/mcp", "headers": {"Authorization": SECRET}},
        {
            "url": "https://example.invalid/mcp",
            "headers": {"X-Key": f"Bearer {SECRET}"},
        },
        {"url": f"https://example.invalid/mcp?key={SECRET}"},
        {"url": f"https://user:{SECRET}@example.invalid/mcp"},
    ],
    ids=["env", "env-suffix", "env-lowercase", "header", "bearer", "query", "userinfo"],
)
def test_literal_secret_values_are_refused(engine, server):
    response = post("/mcp-servers", {"revision": REVISION, "name": "x", **server})
    assert response.status_code == 422
    assert SECRET not in response.text, "the refusal echoed the secret"
    assert not engine.writes


@pytest.mark.parametrize(
    ("url", "detail"),
    [
        (f"https://example.invalid/mcp?key={SECRET}", mcp_servers.URL_SECRET),
        (f"https://example.invalid/mcp#{SECRET}", mcp_servers.URL_SECRET),
        (f"https://user:{SECRET}@example.invalid/mcp", mcp_servers.URL_SECRET),
        ("ftp://example.invalid/mcp", mcp_servers.URL_FORM),
    ],
    ids=["query", "fragment", "userinfo", "scheme"],
)
def test_a_bad_url_gets_its_reason(engine, url, detail):
    response = post("/mcp-servers", {"revision": REVISION, "name": "x", "url": url})
    assert (response.status_code, response.json()) == (
        422,
        {"code": "invalid", "detail": detail},
    )
    assert not engine.writes


def test_a_taken_name_is_named_in_the_refusal(monkeypatch):
    class Client:
        async def call(self, method, deadline=None, **params):
            if method == "mcp_server_add":
                raise Rejected({"code": -32602})
            item = {"name": "docs", "scope": "user"}
            return {"revision": REVISION, "data": {"items": [item]}}

    @asynccontextmanager
    async def controller(_path):
        yield Client()

    monkeypatch.setattr(mcp_servers, "_controller", controller)
    mutation = {"name": "docs", "command": "x", "scope": "user"}
    with pytest.raises(Problem) as refused:
        asyncio.run(mcp_servers.write("p", "mcp_server_add", REVISION, mutation))
    assert (refused.value.status, refused.value.code, refused.value.detail) == (
        409,
        "exists",
        "a server named “docs” exists.",
    )
    other = {**mutation, "name": "new"}
    with pytest.raises(Problem) as refused:
        asyncio.run(mcp_servers.write("p", "mcp_server_add", REVISION, other))
    assert refused.value.code == "invalid"


def test_add_forwards_references_with_the_revision_in_user_scope(engine):
    server = {
        "name": "docs",
        "url": "https://example.invalid/mcp",
        "headers": {"Authorization": "Bearer ${DOCS_TOKEN}"},
    }
    response = post("/mcp-servers", {"revision": REVISION, **server})
    assert response.status_code == 200
    assert engine.writes == [
        (
            "mcp_server_add",
            REVISION,
            {**server, "oauth": False, "enabled": True, "scope": "user"},
        )
    ]


def test_writes_without_a_revision_are_refused(engine):
    response = post("/mcp-servers/docs/enabled", {"enabled": True})
    assert response.status_code == 422
    assert not engine.writes


def _file(tmp_path, text, mode=0o600):
    path = tmp_path / "mcp.env"
    path.write_text(text)
    path.chmod(mode)
    return path


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o644])
def test_mcp_env_refuses_a_shared_file(tmp_path, mode):
    path = _file(tmp_path, f"API_KEY={SECRET}\n", mode)
    with pytest.raises(ValueError, match="owner-only") as error:
        mcp_env.read(path)
    assert SECRET not in str(error.value)


def test_mcp_env_parses_names_and_values(tmp_path):
    path = _file(tmp_path, f"# docs\n\nAPI_KEY={SECRET}\nOTHER=a=b c\n")
    assert mcp_env.read(path) == {"API_KEY": SECRET, "OTHER": "a=b c"}
    assert mcp_env.read(tmp_path / "missing") == {}


@pytest.mark.parametrize(
    "text",
    [
        f"API_KEY={SECRET}\nAPI_KEY={SECRET}\n",
        f"ZETA_MCP_CONFIG={SECRET}\n",
        f"PATH={SECRET}\n",
        f"GIT_CONFIG_GLOBAL={SECRET}\n",
        f"GH_TOKEN={SECRET}\n",
        f"GITHUB_TOKEN={SECRET}\n",
        f"SSH_AUTH_SOCK={SECRET}\n",
        f"lower={SECRET}\n",
        f"{SECRET}\n",
        "EMPTY=\n",
    ],
    ids=[
        "duplicate",
        "zeta-prefix",
        "path",
        "git-prefix",
        "gh-prefix",
        "github-token",
        "ssh-agent",
        "lowercase",
        "no-equals",
        "empty",
    ],
)
def test_mcp_env_refuses_bad_lines_without_echoing_values(tmp_path, text):
    path = _file(tmp_path, text)
    with pytest.raises(ValueError, match="line") as error:
        mcp_env.read(path)
    assert SECRET not in str(error.value)


def test_mcp_env_loader_drops_the_inherited_ssh_agent(tmp_path, monkeypatch):
    """launchd gives the job the operator's ssh-agent socket; zeta never gets it."""
    path = _file(tmp_path, f"API_KEY={SECRET}\n")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/private/tmp/agent.sock")
    calls = []
    monkeypatch.setattr(mcp_env.os, "execve", lambda *args: calls.append(args))
    mcp_env.main([str(path), "--", "/bin/zeta", "serve"])
    [(program, argv, env)] = calls
    assert (
        program == "/bin/zeta"
        and argv == ["/bin/zeta", "serve"]
        and env["API_KEY"] == SECRET
    )
    assert "SSH_AUTH_SOCK" not in env


def test_mcp_env_write_sets_one_value_owner_only(tmp_path):
    path = _file(tmp_path, "KEEP=1\nAPI_KEY=old\n")
    mcp_env.write(path, "API_KEY", SECRET)
    assert mcp_env.read(path) == {"KEEP": "1", "API_KEY": SECRET}
    assert os.stat(path).st_mode & 0o777 == 0o600
    with pytest.raises(ValueError, match="one line"):
        mcp_env.write(path, "API_KEY", "a\nB=c")
    assert mcp_env.read(path) == {"KEEP": "1", "API_KEY": SECRET}


# ---- NM-260 M3: OAuth sign-in on one held connection -------------------------

MARK_STATE = "st8-marker-d41d8cd9"
MARK_CODE = "code-marker-98f00b20"
PROVIDER_URL = (
    "https://auth.example.invalid/authorize?response_type=code&client_id=c"
    "&redirect_uri=http%3A%2F%2F127.0.0.1%3A49152%2Fcallback"
    f"&state={MARK_STATE}&code_challenge=x&code_challenge_method=S256"
)
CALLBACK = f"http://127.0.0.1:49152/callback?code={MARK_CODE}&state={MARK_STATE}"


def hello(remote=True):
    features = [*FEATURES, *([MCP_AUTH_REMOTE] if remote else [])]
    return {
        "protocol_version": "1.2",
        "instance_id": "i",
        "capabilities": {"features": features},
        "enforce_approvals": False,
        "default_approval_mode": "allow",
    }


class Zeta(Client):
    """A held engine connection: the real hello check, scripted replies."""

    def __init__(self, replies):
        self.capabilities = []
        self.replies = replies
        self.calls = []
        self.closed = False

    async def call(self, method, /, *, deadline=None, **params):
        if self.closed:
            raise Unavailable("engine disconnected")
        self.calls.append((method, params))
        reply = self.replies[method]
        reply = reply.pop(0) if isinstance(reply, list) else reply
        reply = reply() if callable(reply) else reply
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def close(self):
        self.closed = True


class SignIn:
    """The sign-in routes on one app with a scripted engine and clock."""

    def __init__(self, remote=True, start=None, status="pending"):
        self.now = 1000.0
        self.zetas = []
        self.replies = {
            "hello": hello(remote),
            "mcp_auth_start": start
            or {"data": {"state": "pending", "authorization_url": PROVIDER_URL}},
            "mcp_auth_status": {"data": {"state": status}},
            "mcp_auth_complete": {"data": {"state": "pending"}},
            "mcp_auth_cancel": {"data": {"state": "cancelled"}},
        }
        self.flow = mcp_servers.McpSignIn(
            "sock", connect=self.connect, clock=lambda: self.now
        )
        self.app = FastAPI()
        self.app.include_router(router)
        self.app.state.mcp_sign_in = self.flow

    async def connect(self, _path):
        zeta = Zeta(self.replies)
        self.zetas.append(zeta)
        return zeta

    def set(self, method, reply):
        self.replies[method] = reply

    async def send(self, method, path, body=None):
        transport = httpx2.ASGITransport(app=self.app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://t") as c:
            kwargs = {"json": body} if body is not None else {}
            return await asyncio.wait_for(
                c.request(method, "/agent/api/mcp-servers" + path, **kwargs), 10
            )

    def start(self, name="docs"):
        return self.send("POST", f"/{name}/sign-in", {"revision": REVISION})

    def paste(self, url=CALLBACK, name="docs"):
        return self.send("POST", f"/{name}/sign-in/callback", {"callback_url": url})

    def status(self):
        return self.send("GET", "/sign-in")


def run(scenario):
    async def main():
        flow = SignIn()
        try:
            return await scenario(flow)
        finally:
            await flow.flow.aclose()

    return asyncio.run(main())


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/nm/sign-in", {"revision": REVISION}),
        ("POST", "/nm/sign-in/callback", {"callback_url": CALLBACK}),
        ("DELETE", "/nm/sign-in", None),
    ],
)
def test_sign_in_naming_nm_is_refused_before_the_engine(method, path, body):
    async def scenario(flow):
        response = await flow.send(method, path, body)
        assert (response.status_code, response.json()["code"]) == (403, "reserved")
        assert not flow.zetas, "a reserved sign-in reached zeta"

    run(scenario)


@pytest.mark.parametrize("remote", [True, False])
def test_sign_in_needs_the_remote_feature_from_the_hello_reply(remote):
    async def main():
        flow = SignIn(remote=remote)
        try:
            response = await flow.start()
            methods = [m for m, _ in flow.zetas[0].calls]
            if remote:
                assert response.status_code == 202
                assert methods == ["hello", "mcp_auth_start"]
                assert flow.zetas[0].calls[1][1]["remote"] is True
            else:
                assert response.status_code == 409
                assert response.json() == {
                    "code": "oauth_remote_unsupported",
                    "detail": mcp_servers.UNSUPPORTED,
                }
                assert methods == ["hello"], "an old engine was asked to start"
                assert flow.zetas[0].closed
                assert (await flow.status()).json() == {"state": "idle"}
        finally:
            await flow.flow.aclose()

    asyncio.run(main())


def test_the_attempt_lives_on_the_starting_connection():
    async def scenario(flow):
        response = await flow.start()
        assert response.status_code == 202
        assert response.json() == {
            "name": "docs",
            "state": "pending",
            "provider": "auth.example.invalid",
            "expires_in": 300,
            "authorization_url": PROVIDER_URL,
        }
        assert (await flow.status()).json() == {
            "name": "docs",
            "state": "pending",
            "submitted": False,
        }
        for name in ("docs", "other"):
            again = await flow.start(name)
            assert (again.status_code, again.json()["code"]) == (409, "sign_in_pending")
        assert len(flow.zetas) == 1, "a second start reached the engine"
        assert (await flow.paste()).json()["submitted"] is True
        flow.set("mcp_auth_status", {"data": {"state": "succeeded"}})
        assert (await flow.status()).json() == {"name": "docs", "state": "succeeded"}
        (zeta,) = flow.zetas
        assert [m for m, _ in zeta.calls] == [
            "hello",
            "mcp_auth_start",
            "mcp_auth_status",
            "mcp_auth_complete",
            "mcp_auth_status",
        ]
        assert zeta.closed, "a terminal attempt kept its connection"
        # A new attempt may start once the last one ended.
        assert (await flow.start("other")).status_code == 202
        assert len(flow.zetas) == 2

    run(scenario)


def test_a_start_that_does_not_reach_pending_is_a_plain_failure():
    async def main():
        flow = SignIn(start={"data": {"state": "failed"}})
        response = await flow.start()
        assert (response.status_code, response.json()) == (
            409,
            {"code": "sign_in_failed", "detail": mcp_servers.START_FAILED},
        )
        assert flow.zetas[0].closed
        assert (await flow.status()).json() == {"name": "docs", "state": "failed"}

    asyncio.run(main())


@pytest.mark.parametrize(
    ("elapsed", "submitted", "outcome"),
    [(299, False, "failed"), (300, False, "expired"), (400, True, "failed")],
)
def test_a_late_failure_without_a_callback_is_expired(elapsed, submitted, outcome):
    async def scenario(flow):
        # zeta's deadline starts before its start reply: discovery takes 5 s here.
        pending = flow.replies["mcp_auth_start"]

        def slow_start():
            flow.now += 5
            return pending

        flow.set("mcp_auth_start", slow_start)
        await flow.start()
        if submitted:
            await flow.paste()
        flow.now += elapsed - 5
        flow.set("mcp_auth_status", {"data": {"state": "failed"}})
        assert (await flow.status()).json() == {"name": "docs", "state": outcome}

    run(scenario)


def test_the_backstop_cancels_an_abandoned_attempt(monkeypatch):
    monkeypatch.setattr(mcp_servers, "SIGN_IN_DEADLINE", 0.01)
    monkeypatch.setattr(mcp_servers, "SIGN_IN_GRACE", 0.02)
    monkeypatch.setattr(mcp_servers, "SIGN_IN_POLL", 0.01)

    async def scenario(flow):
        await flow.start()
        zeta = flow.zetas[0]
        for _ in range(500):
            if zeta.closed:
                break
            await asyncio.sleep(0.01)
        assert zeta.closed, "the backstop left the connection open"
        assert ("mcp_auth_cancel", {"name": "docs"}) in zeta.calls
        assert flow.flow._view() == {"name": "docs", "state": "expired"}

    run(scenario)


@pytest.mark.parametrize(
    ("error", "status", "code", "pending"),
    [
        (
            {"code": -32602, "data": {"reason": "callback_url_invalid"}},
            422,
            "callback_url_invalid",
            True,
        ),
        (
            {"code": -32602, "data": {"reason": "state_mismatch"}},
            422,
            "state_mismatch",
            True,
        ),
        (
            {"code": -32005, "data": {"code": "mcp_auth_expired"}},
            409,
            "sign_in_expired",
            False,
        ),
        (
            {"code": -32005, "data": {"code": "mcp_auth_not_pending"}},
            409,
            "sign_in_ended",
            False,
        ),
    ],
    ids=["invalid", "mismatch", "expired", "not-pending"],
)
def test_callback_refusals_are_fixed_text(error, status, code, pending):
    async def scenario(flow):
        await flow.start()
        flow.set("mcp_auth_complete", Rejected(error))
        flow.set("mcp_auth_status", {"data": {"state": "idle"}})
        response = await flow.paste()
        assert (response.status_code, response.json()["code"]) == (status, code)
        assert flow.zetas[0].closed is not pending
        if pending:
            assert flow.flow._phase == "pending", "a refused paste ended the attempt"

    run(scenario)


def test_a_callback_already_taken_keeps_polling():
    async def scenario(flow):
        await flow.start()
        error = {
            "code": -32005,
            "data": {"code": "mcp_auth_callback_already_submitted"},
        }
        flow.set("mcp_auth_complete", Rejected(error))
        response = await flow.paste()
        assert response.status_code == 202
        assert response.json() == {
            "name": "docs",
            "state": "pending",
            "submitted": True,
        }
        assert not flow.zetas[0].closed

    run(scenario)


@pytest.mark.parametrize(
    "body",
    [{"callback_url": "x" * 4097}, {"callback_url": 1}, {"callback_url": "é" * 2049}],
    ids=["chars", "type", "bytes"],
)
def test_a_bad_callback_body_never_reaches_the_engine(body):
    async def scenario(flow):
        await flow.start()
        response = await flow.send("POST", "/docs/sign-in/callback", body)
        assert response.status_code == 422
        assert [m for m, _ in flow.zetas[0].calls] == ["hello", "mcp_auth_start"]

    run(scenario)


def test_a_lost_connection_is_an_outage_then_an_ended_attempt():
    async def scenario(flow):
        assert (await flow.start()).status_code == 202
        flow.set("mcp_auth_status", Unavailable("engine disconnected"))
        # The read that finds the connection gone is the outage, not an outcome.
        lost = await flow.status()
        assert lost.status_code == 503, f"an outage read as an outcome: {lost.json()}"
        assert lost.json()["code"] == "engine_unavailable"
        assert flow.zetas[0].closed, "a lost attempt kept its connection"
        # The next read answers what happened; nothing reconnects or restarts it.
        assert (await flow.status()).json() == {"name": "docs", "state": "ended"}
        assert len(flow.zetas) == 1

    run(scenario)


def test_cancel_ends_the_attempt_and_closes():
    async def scenario(flow):
        await flow.start()
        response = await flow.send("DELETE", "/docs/sign-in")
        assert response.json() == {"name": "docs", "state": "cancelled"}
        assert flow.zetas[0].closed
        again = await flow.send("DELETE", "/docs/sign-in")
        assert (again.status_code, again.json()["code"]) == (409, "sign_in_not_pending")

    run(scenario)


@pytest.mark.parametrize(
    "url",
    [
        PROVIDER_URL.replace("https://", "javascript://"),
        PROVIDER_URL.replace("https://", "http://"),
        PROVIDER_URL.replace("https://", "https://user@"),
        PROVIDER_URL + "#frag",
        PROVIDER_URL.replace(
            "redirect_uri=http%3A%2F%2F127.0.0.1", "redirect_uri=http%3A%2F%2Fevil"
        ),
        PROVIDER_URL + " x",
        None,
    ],
    ids=["scheme", "http", "userinfo", "fragment", "redirect", "space", "missing"],
)
def test_a_bad_authorization_url_is_refused(url):
    async def main():
        flow = SignIn(start={"data": {"state": "pending", "authorization_url": url}})
        response = await flow.start()
        assert (response.status_code, response.json()["code"]) == (
            503,
            "engine_unavailable",
        )
        assert MARK_STATE not in response.text
        assert flow.zetas[0].closed

    asyncio.run(main())


def test_loopback_http_authorization_url_is_accepted():
    url = PROVIDER_URL.replace("https://auth.example.invalid", "http://127.0.0.1:8765")
    assert mcp_servers.provider_host(url) == "127.0.0.1"


def test_secrets_never_leave_the_start_reply(caplog):
    """The provider URL's state and the pasted code show up only in the start reply."""
    caplog.set_level(logging.DEBUG)
    bodies = []

    async def scenario(flow):
        started = await flow.start()
        assert MARK_STATE in started.text
        for response in (
            await flow.status(),
            await flow.paste(),
            await flow.start("other"),
            await flow.paste(CALLBACK, name="other"),
        ):
            bodies.append(response.text)
        flow.set(
            "mcp_auth_complete",
            Rejected({"code": -32602, "data": {"reason": "state_mismatch"}}),
        )
        bodies.append((await flow.paste()).text)
        flow.set("mcp_auth_status", {"data": {"state": "succeeded"}})
        bodies.append((await flow.status()).text)
        bodies.append((await flow.status()).text)

    run(scenario)
    bad = SignIn(
        start={
            "data": {"state": "pending", "authorization_url": "ftp://x?" + MARK_STATE}
        }
    )
    bodies.append(asyncio.run(bad.start()).text)
    assert any("outcome=succeeded" in r.getMessage() for r in caplog.records)
    for text in [*bodies, *(r.getMessage() for r in caplog.records)]:
        assert MARK_STATE not in text and MARK_CODE not in text, text
    model = LoginCallback(callback_url=CALLBACK)
    assert MARK_CODE not in repr(model)
