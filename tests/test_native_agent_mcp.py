"""NM-260 M2: the engine MCP servers API and the private mcp.env file."""

import asyncio
import os

import httpx2
import pytest
from fastapi import FastAPI
from nm_platform import mcp_env
from nm_svc_agent.main_api import router

REVISION = "a" * 64
SECRET = "sk-live-0123456789"


class Engine:
    """The service seam: records what would reach zeta."""

    def __init__(self):
        self.writes = []
        self.actions = []

    async def mcp_write(self, method, revision, mutation):
        self.writes.append((method, revision, mutation))
        return {"revision": REVISION, "servers": [], "restart": {}}

    async def mcp_test(self, name, revision):
        self.actions.append(("test", name))
        return {"status": "ok", "tool_count": 1}

    async def mcp_logout(self, name, revision):
        self.actions.append(("logout", name))
        return {"revision": REVISION, "servers": []}


def post(path, body):
    async def run():
        engine = Engine()
        app = FastAPI()
        app.include_router(router)
        app.state.main_thread = engine
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://t") as c:
            response = await asyncio.wait_for(
                c.post("/agent/api" + path, json=body), 10
            )
        return response, engine

    return asyncio.run(run())


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/mcp/servers", {"name": "nm", "command": "x"}),
        ("/mcp/servers", {"name": "NM", "url": "https://example.invalid/mcp"}),
        ("/mcp/servers/nm/enabled", {"enabled": False}),
        ("/mcp/servers/nm/remove", {}),
        ("/mcp/servers/nm/test", {}),
        ("/mcp/servers/nm/logout", {}),
    ],
)
def test_every_write_naming_nm_is_refused_before_the_engine(path, body):
    response, engine = post(path, {"revision": REVISION, **body})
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
def test_literal_secret_values_are_refused(server):
    response, engine = post(
        "/mcp/servers", {"revision": REVISION, "name": "x", **server}
    )
    assert response.status_code == 422
    assert SECRET not in response.text, "the refusal echoed the secret"
    assert not engine.writes


def test_add_forwards_references_with_the_revision_in_user_scope():
    server = {
        "name": "docs",
        "url": "https://example.invalid/mcp",
        "headers": {"Authorization": "Bearer ${DOCS_TOKEN}"},
    }
    response, engine = post("/mcp/servers", {"revision": REVISION, **server})
    assert response.status_code == 200
    assert engine.writes == [
        (
            "mcp_server_add",
            REVISION,
            {**server, "oauth": False, "enabled": True, "scope": "user"},
        )
    ]


def test_writes_without_a_revision_are_refused():
    response, engine = post("/mcp/servers/docs/enabled", {"enabled": True})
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
