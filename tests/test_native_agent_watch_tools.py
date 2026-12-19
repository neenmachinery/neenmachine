"""The agent's watcher tools (NM-260 A4): audited nm_write host actions on the
watcher store, and the read endpoints behind `watch.*` and the web view."""

import asyncio

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nm_core.manifest import discover
from nm_core.web import REPO_ROOT
from nm_svc_agent import registry as reg
from nm_svc_agent import watchers
from nm_svc_agent.main_api import router
from nm_svc_agent.main_thread import MainThread
from nm_svc_agent.registry import RegistryError
from nm_svc_agent.tools import MCP_PATH, NM_WRITE, Tools
from nm_svc_agent.watch_tools import ACTIONS, CREATE, DELETE, PAUSE, UPDATE
from test_native_agent_main_api import mounted, within
from test_native_agent_main_thread import rows
from test_native_agent_media import runner_for_writes


def spec(name, **filter):
    return {"name": name, "filter": {"source": "github", **filter}}


@pytest.fixture
def store():
    asyncio.run(MainThread.open())  # hits read main_thread_messages
    watchers.initialize()


def test_agent_writes_are_audited_and_owned_by_the_agent(store):
    async def check():
        _main, service, client, _ = await mounted()
        runner = runner_for_writes(service)

        async def write(name, params):
            return await runner._mutate(ACTIONS[name].prepare(params), ["h"])

        try:
            created = await write(CREATE, spec("deploys", kinds=["failure"]))
            assert created["created_by"] == "agent" and created["version"] == 1
            id = created["id"]
            updated = await write(
                UPDATE,
                {"id": id, "version": 1}
                | spec("deploys", match={"title": "fail"})
                | {"judge": {"question": "Is it main?", "threshold": 0.5}},
            )
            assert updated["version"] == 2 and updated["created_by"] == "agent"
            assert updated["filter"]["match"] == {"title": "fail"}
            assert updated["judge"] == {"question": "Is it main?", "threshold": 0.5}
            stale = await write(UPDATE, {"id": id, "version": 1} | spec("other"))
            assert stale["error"] == "conflict"
            assert stale["read_after"] == "watch.get"
            assert "version 2" in stale["detail"]
            paused = await write(PAUSE, {"id": id, "version": 2, "paused": True})
            assert paused["enabled"] is False and paused["version"] == 3
            assert await write(DELETE, {"id": id, "version": 3}) == {"deleted": True}
            missing = await write(DELETE, {"id": id, "version": 3})
            assert missing["error"] == "not_found"
            assert watchers.list_watchers() == []
        finally:
            await client.aclose()
        audit = rows("SELECT type,tool,summary,result FROM audit_events ORDER BY rowid")
        assert [(a["type"], a["tool"], a["result"]) for a in audit] == [
            ("dispatched", CREATE, None),
            ("result", CREATE, "done"),
            ("dispatched", UPDATE, None),
            ("result", UPDATE, "done"),
            ("dispatched", UPDATE, None),
            ("result", UPDATE, "stale"),
            ("dispatched", PAUSE, None),
            ("result", PAUSE, "done"),
            ("dispatched", DELETE, None),
            ("result", DELETE, "done"),
            ("dispatched", DELETE, None),
            ("result", DELETE, "failed"),
        ]
        assert audit[0]["summary"] == "Create watcher deploys (watch.create)"
        assert audit[6]["summary"] == f"Pause watcher {id} (watch.pause)"

    asyncio.run(within(check()))


def mcp_write(client, action, params):
    frame = {
        "id": 1,
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {"name": NM_WRITE, "arguments": {"action": action, "params": params}},
    }
    response = client.post(MCP_PATH, json=frame)
    assert response.status_code == 200, response.text
    return response.json()["result"]


def test_refusals_over_mcp_limit_guard_and_store_owned_fields(store, monkeypatch):
    tools = Tools({m.name: m for m in discover(REPO_ROOT)})
    ran = []

    async def mutate(validated, headers):
        ran.append(validated.name)
        return await asyncio.to_thread(validated.run)

    headers = tools.begin_main("c", mutate)[0]["headers"]
    app = FastAPI()
    app.post(MCP_PATH)(tools.endpoint)
    monkeypatch.setattr(watchers, "MAX_WATCHERS", 1)
    with TestClient(app, headers=headers) as client:
        # Owner, state, and operator-only fields are the store's, never the agent's.
        for field, value in (
            ("created_by", "operator"),
            ("urgent", True),
            ("enabled", False),
            ("version", 1),
        ):
            result = mcp_write(client, CREATE, spec("x") | {field: value})
            assert result["isError"] is True
            assert '"invalid_params"' in result["content"][0]["text"]
        # The store's pattern guard, with its own message.
        result = mcp_write(client, CREATE, spec("x", match={"title": "(a+)+"}))
        text = result["content"][0]["text"]
        assert result["isError"] and "cannot repeat inside a repeat" in text
        # Stale and missing versions are refused before the store.
        result = mcp_write(client, UPDATE, spec("x") | {"id": 1})
        assert '"params.version"' in result["content"][0]["text"]
        assert ran == []
        assert mcp_write(client, CREATE, spec("one"))["isError"] is False
        result = mcp_write(client, CREATE, spec("two"))
        assert result["isError"] is True
        text = result["content"][0]["text"]
        assert '"code": "limit"' in text and "at most 1 watchers" in text
    assert [w["name"] for w in watchers.list_watchers()] == ["one"]
    assert ran == [CREATE, CREATE]
    with pytest.raises(RegistryError) as raised:
        ACTIONS[PAUSE].prepare({"id": 1, "version": 1, "paused": "yes"})
    assert raised.value.code == "invalid_params" and raised.value.name == PAUSE


def hit(watcher_id, n, outcome="delivered"):
    return {
        "watcher_id": watcher_id,
        "watcher_version": 1,
        "activity_id": 100 + n,
        "source": "github",
        "external_id": f"x{n}",
        "judge": {"passed": True, "probability": 0.9},
        "outcome": outcome,
        "main_event_id": f"e{n}" if outcome == "delivered" else None,
        "kind": "push",
        "title": f"event {n}",
    }


class FakeActivity:
    async def latest(self, limit):
        assert limit == 50
        return [
            {"id": 7, "source": "github", "kind": "failure", "title": "deploy failed"},
            {"id": 6, "source": "github", "kind": "failure", "title": "test failed"},
            {"id": 5, "source": "email", "kind": "message", "title": "deploy"},
        ]


def test_read_endpoints_page_hits_and_dry_run(store):
    first = watchers.create(spec("a", match={"title": "x"}), created_by="operator")
    second = watchers.create(spec("b"), created_by="agent")
    watchers.commit([hit(first["id"], n) for n in range(5)])
    watchers.commit([hit(second["id"], 9, "judge_rejected")])
    app = FastAPI()
    app.include_router(router)
    app.state.activity = FakeActivity()

    async def check():
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://t/agent/api"
        ) as client:

            async def get(path, **params):
                response = await client.get(path, params=params)
                return response.status_code, response.json()

            status, body = await get("/watchers", limit=1, offset=1)
            assert status == 200 and body["total"] == 2
            assert [w["name"] for w in body["watchers"]] == ["b"]
            status, body = await get(f"/watchers/{first['id']}")
            assert body["created_by"] == "operator" and body["version"] == 1
            assert (await get("/watchers/999"))[1]["code"] == "not_found"
            assert (await get("/watchers/x"))[0] == 422
            pages, before = [], None
            while True:
                extra = {"before": before} if before else {}
                _, body = await get(f"/watchers/{first['id']}/hits", limit=2, **extra)
                pages.append([h["external_id"] for h in body["hits"]])
                before = body["next_before"]
                if before is None:
                    break
            assert pages == [["x4", "x3"], ["x2", "x1"], ["x0"]]
            _, body = await get("/watch-hits", limit=2)
            trace = body["hits"][0]
            assert trace["watcher_id"] == second["id"]
            assert trace["outcome"] == "judge_rejected" and trace["activity_id"] == 109
            assert trace["main_event_id"] is None
            assert (trace["kind"], trace["title"]) == ("push", "event 9")
            assert body["hits"][1]["main_event_id"] == "e4"
            assert body["hits"][1]["judge"] == {"passed": True, "probability": 0.9}
            # Dry run: the filter only, over the last 50 events.
            response = await client.post(
                "/watchers/test",
                json={"source": "github", "match": {"title": "deploy"}},
            )
            assert response.json() == {
                "checked": 3,
                "matched": [
                    {
                        "id": 7,
                        "kind": "failure",
                        "title": "deploy failed",
                        "occurred_at": None,
                    }
                ],
            }
            response = await client.post(
                "/watchers/test", json={"source": "github", "match": {"t": "(a*)*"}}
            )
            assert response.status_code == 422
            assert response.json()["detail"] == (
                "match.t: a pattern cannot repeat inside a repeat"
            )

    asyncio.run(within(check()))


def test_watch_queries_keep_rules_and_drop_unknown_fields(store, monkeypatch):
    registry = reg.Registry({m.name: m for m in discover(REPO_ROOT)})
    created = watchers.create(
        spec("deploys", match={"extra.repo": "^nm$"}, exclude={"title": "draft"}),
        created_by="agent",
    )
    calls = []

    def request(manifest, method, path, *args, **kwargs):
        calls.append((manifest.name, method, path))
        return 200, watchers.get(created["id"]) | {"token": "private"}

    monkeypatch.setattr(reg, "request", request)
    value = registry.query("watch.get", {"id": str(created["id"])})
    assert calls == [("agent", "GET", f"/watchers/{created['id']}")]
    assert "token" not in value
    assert value["filter"]["match"] == {"extra.repo": "^nm$"}
    assert value["filter"]["exclude"] == {"title": "draft"}
    assert value["created_by"] == "agent" and value["version"] == 1


def test_operator_writes_validate_cas_own_and_audit(store):
    """The web's watcher writes: strict bodies, created_by=operator,
    compare-and-set on version, the body cap, and audit rows with actor
    `operator` around each write."""

    async def check():
        main, _service, client, _ = await mounted()
        async with client:
            api = "/agent/api/watchers"

            async def call(method, path="", **kwargs):
                response = await within(client.request(method, api + path, **kwargs))
                return response.status_code, response.json()

            status, body = await call("POST", json=spec("mine", kinds=["push"]))
            assert status == 201 and body["created_by"] == "operator"
            assert body["version"] == 1 and body["enabled"]
            id = body["id"]
            # The owner and the version are the store's.
            for extra in ({"created_by": "agent"}, {"version": 3}, {"urgent": True}):
                status, body = await call("POST", json={**spec("x"), **extra})
                assert (status, body["code"]) == (422, "invalid")
            status, body = await call("POST", json=spec("x", match={"title": "(a+)+"}))
            assert status == 422
            assert body["detail"] == (
                "filter.match.title: a pattern cannot repeat inside a repeat"
            )
            status, body = await call(
                "POST",
                content=b"{" + b" " * (70 * 1024) + b"}",
                headers={"content-type": "application/json"},
            )
            assert (status, body["code"]) == (413, "too_large")
            assert (await call("POST", json=spec("mine")))[1]["code"] == "name_taken"
            assert len(watchers.list_watchers()) == 1

            replace = {**spec("renamed"), "judge": {"question": "q?", "threshold": 1}}
            status, body = await call("PUT", f"/{id}", json={**replace, "version": 1})
            assert status == 200 and body["version"] == 2 and body["name"] == "renamed"
            assert body["created_by"] == "operator"
            # A stale version changes nothing.
            status, body = await call("PUT", f"/{id}", json={**spec("y"), "version": 1})
            assert (status, body["code"]) == (409, "conflict")
            status, body = await call(
                "POST", f"/{id}/pause", json={"version": 1, "paused": True}
            )
            assert (status, body["code"]) == (409, "conflict")
            status, body = await call(
                "POST", f"/{id}/pause", json={"version": 2, "paused": True}
            )
            assert status == 200 and not body["enabled"] and body["version"] == 3
            assert (await call("DELETE", f"/{id}", params={"version": 2}))[0] == 409
            assert watchers.get(id)["name"] == "renamed"
            status, body = await call("DELETE", f"/{id}", params={"version": 3})
            assert (status, body) == (200, {"deleted": True})
            assert (await call("DELETE", f"/{id}", params={"version": 3}))[0] == 404
            assert watchers.list_watchers() == []

        audit = await main._db(
            lambda db: [
                tuple(row)
                for row in db.execute(
                    "SELECT type, tool, result, actor FROM audit_events ORDER BY rowid"
                )
            ]
        )
        # Refused before the store (422, 413) writes no row; every store
        # call writes a dispatched and a result row.
        assert audit == [
            ("dispatched", "watch.create", None, "operator"),
            ("result", "watch.create", "done", "operator"),
            ("dispatched", "watch.create", None, "operator"),
            ("result", "watch.create", "failed", "operator"),
            ("dispatched", "watch.update", None, "operator"),
            ("result", "watch.update", "done", "operator"),
            ("dispatched", "watch.update", None, "operator"),
            ("result", "watch.update", "stale", "operator"),
            ("dispatched", "watch.pause", None, "operator"),
            ("result", "watch.pause", "stale", "operator"),
            ("dispatched", "watch.pause", None, "operator"),
            ("result", "watch.pause", "done", "operator"),
            ("dispatched", "watch.delete", None, "operator"),
            ("result", "watch.delete", "stale", "operator"),
            ("dispatched", "watch.delete", None, "operator"),
            ("result", "watch.delete", "done", "operator"),
            ("dispatched", "watch.delete", None, "operator"),
            ("result", "watch.delete", "failed", "operator"),
        ]

    asyncio.run(within(check()))


def test_operator_writes_refuse_cross_origin():
    from nm_svc_agent.app import app
    from test_trust import request_status

    cross = [
        ("origin", "https://elsewhere.example.invalid"),
        ("sec-fetch-site", "cross-site"),
    ]
    assert request_status(app, "POST", "/agent/api/watchers", cross) == 403
