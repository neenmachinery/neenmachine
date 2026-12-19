"""NM-260 M2: the engine MCP servers API and the private mcp.env file."""

import asyncio
import os
from contextlib import asynccontextmanager

import httpx2
import pytest
from fastapi import FastAPI
from nm_platform import mcp_env
from nm_svc_agent import mcp_servers
from nm_svc_agent.main_api import router
from nm_svc_agent.zeta_client import Problem, Rejected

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
        f"lower={SECRET}\n",
        f"{SECRET}\n",
        "EMPTY=\n",
    ],
    ids=["duplicate", "zeta-prefix", "path", "lowercase", "no-equals", "empty"],
)
def test_mcp_env_refuses_bad_lines_without_echoing_values(tmp_path, text):
    path = _file(tmp_path, text)
    with pytest.raises(ValueError, match="line") as error:
        mcp_env.read(path)
    assert SECRET not in str(error.value)


def test_mcp_env_write_sets_one_value_owner_only(tmp_path):
    path = _file(tmp_path, "KEEP=1\nAPI_KEY=old\n")
    mcp_env.write(path, "API_KEY", SECRET)
    assert mcp_env.read(path) == {"KEEP": "1", "API_KEY": SECRET}
    assert os.stat(path).st_mode & 0o777 == 0o600
    with pytest.raises(ValueError, match="one line"):
        mcp_env.write(path, "API_KEY", "a\nB=c")
    assert mcp_env.read(path) == {"KEEP": "1", "API_KEY": SECRET}
