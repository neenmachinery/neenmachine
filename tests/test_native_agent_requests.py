"""The requests view (NM-260 E2): relay inbox and attention parsing and error mapping."""

import asyncio
from contextlib import asynccontextmanager

import httpx2
import pytest
from fastapi import FastAPI
from nm_core.agent import FEATURES, MAIN_FEATURES, REQUESTS_FEATURES
from nm_svc_agent import zeta_view
from nm_svc_agent.main_api import router
from nm_svc_agent.requests_view import (
    MAX_BODY_BYTES,
    Requests,
    shape_attention_item,
    shape_inbox_detail,
    shape_inbox_item,
)
from nm_svc_agent.zeta_client import Client, Rejected, Unavailable

PROJECT = "p_" + "1" * 32
MSG_1 = "a" * 32
MSG_2 = "b" * 32
MSG_LOCAL = "c" * 32
TS_NS = 1_797_000_000_000_000_000


def inbox_row(message_id=MSG_1, **overrides):
    return {
        "message_id": message_id,
        "project_id": PROJECT,
        "origin": "relay",
        "relay_message_id": message_id,
        "kind": "question",
        "status": "new",
        "sender": "desk/p_other/worker",
        "summary": "approve release?",
        "created_ns": TS_NS,
        "updated_ns": TS_NS + 1_000_000_000,
        "trusted_assignment": False,
        "has_body": True,
        "extra_secret_field": "must be dropped",
        **overrides,
    }


def attention_row(attention_id="att-1", **overrides):
    return {
        "attention_id": attention_id,
        "project_id": PROJECT,
        "session_id": "s-root",
        "kind": "decision",
        "requires_action": True,
        "status": "open",
        "title": "pick backup window",
        "created_ns": TS_NS,
        "updated_ns": TS_NS,
        "extra_field": "must be dropped",
        **overrides,
    }


class FakeZeta:
    """One controller connection; `replies` maps a method to a reply, list, or error."""

    check_hello = Client.check_hello

    def __init__(
        self, replies, features=(*FEATURES, *REQUESTS_FEATURES), projects=None
    ):
        self.replies = replies
        self.features = features
        self.projects = projects
        self.calls = []
        self.closed = False

    async def call(self, method, **params):
        self.calls.append((method, params))
        if method == "hello":
            return {
                "protocol_version": "1.2",
                "instance_id": "i",
                "enforce_approvals": False,
                "default_approval_mode": "allow",
                "capabilities": {"features": list(self.features)},
            }
        if method == "list_projects":
            if self.projects is not None:
                return {"projects": self.projects}
            root = str(zeta_view.workspace_path(zeta_view.data_dir()))
            return {"projects": [{"id": PROJECT, "roots": [root]}]}
        reply = self.replies[method]
        if callable(reply):
            reply = reply(params)
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def close(self):
        self.closed = True


def rejected(number, **data):
    return Rejected({"code": number, "message": "raw zeta secret text", "data": data})


@asynccontextmanager
async def mounted(monkeypatch, zeta):
    async def connect(path):
        if isinstance(zeta, Exception):
            raise zeta
        return zeta

    monkeypatch.setattr(Client, "connect", connect)
    app = FastAPI()

    @app.middleware("http")
    async def no_store(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    app.include_router(router)
    app.state.requests = Requests(None)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


def test_requests_features_are_separate_from_main_features():
    assert REQUESTS_FEATURES == ("projects", "state_read_v1")
    assert not set(REQUESTS_FEATURES).intersection(MAIN_FEATURES)


def test_overview_shapes_relay_inbox_and_open_attention_strictly(monkeypatch):
    local_row = inbox_row(MSG_LOCAL)
    local_row.pop("origin")
    local_row.pop("relay_message_id")
    zeta = FakeZeta(
        {
            "state_inbox": {
                "items": [
                    inbox_row(MSG_1, trusted_assignment=True, status="claimed"),
                    local_row,
                    inbox_row(MSG_2, trusted_assignment=False, has_body=False),
                ],
                "next_cursor": None,
            },
            "state_attention": {
                "items": [
                    attention_row("att-1"),
                    attention_row("att-done", status="done"),
                ],
                "next_cursor": None,
            },
        }
    )

    async def check():
        async with mounted(monkeypatch, zeta) as client:
            response = await client.get("/agent/api/requests")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        body = response.json()
        assert body["project_id"] == PROJECT
        assert len(body["inbox"]) == 2
        assert body["inbox"][0] == {
            "id": MSG_1,
            "origin": "relay",
            "sender": "desk/p_other/worker",
            "kind": "question",
            "title": "approve release?",
            "created_at": body["inbox"][0]["created_at"],
            "updated_at": body["inbox"][0]["updated_at"],
            "status": "claimed",
            "authority": "trusted_assignment",
            "has_body": True,
        }
        assert body["inbox"][0]["created_at"].startswith("2026-")
        assert body["inbox"][1]["id"] == MSG_2
        assert body["inbox"][1]["authority"] == "information"
        assert body["inbox"][1]["has_body"] is False
        assert "extra_secret_field" not in response.text
        assert len(body["attention"]) == 1
        assert body["attention"][0] == {
            "id": "att-1",
            "kind": "decision",
            "title": "pick backup window",
            "requires_action": True,
            "session_id": "s-root",
            "created_at": body["attention"][0]["created_at"],
            "updated_at": body["attention"][0]["updated_at"],
        }
        assert "extra_field" not in response.text
        assert zeta.calls[0][0] == "hello"
        assert set(zeta.calls[0][1]["features"]) == {*FEATURES, *REQUESTS_FEATURES}
        assert (
            "state_attention",
            {"limit": 200, "cursor": None, "project_id": PROJECT, "status": "open"},
        ) in zeta.calls
        assert zeta.closed

    run(check())


def test_overview_paginates_state_inbox_and_state_attention(monkeypatch):
    inbox_pages = {
        None: {"items": [inbox_row(MSG_1)], "next_cursor": "c1"},
        "c1": {"items": [inbox_row(MSG_2)], "next_cursor": None},
    }
    att_pages = {
        None: {"items": [attention_row("att-1")], "next_cursor": "a1"},
        "a1": {
            "items": [attention_row("att-2", kind="answer", requires_action=False)],
            "next_cursor": None,
        },
    }
    zeta = FakeZeta(
        {
            "state_inbox": lambda p: inbox_pages[p["cursor"]],
            "state_attention": lambda p: att_pages[p["cursor"]],
        }
    )

    async def check():
        async with mounted(monkeypatch, zeta) as client:
            body = (await client.get("/agent/api/requests")).json()
        assert [row["id"] for row in body["inbox"]] == [MSG_1, MSG_2]
        assert [row["id"] for row in body["attention"]] == ["att-1", "att-2"]
        assert zeta.closed

    run(check())


@pytest.mark.parametrize(
    "missing",
    ["projects", "state_read_v1"],
)
def test_engine_without_requests_features_turns_the_view_off(monkeypatch, missing):
    kept = tuple(f for f in REQUESTS_FEATURES if f != missing)
    zeta = FakeZeta({}, features=(*FEATURES, *kept))

    async def check():
        async with mounted(monkeypatch, zeta) as client:
            response = await client.get("/agent/api/requests")
        assert response.status_code == 503
        assert response.json() == {
            "code": "requests_unsupported",
            "detail": "this engine cannot show requests.",
            "retryable": False,
        }
        assert zeta.closed

    run(check())


def test_no_hosted_project_returns_409(monkeypatch):
    zeta = FakeZeta({}, projects=[])

    async def check():
        async with mounted(monkeypatch, zeta) as client:
            response = await client.get("/agent/api/requests")
        assert response.status_code == 409
        assert response.json() == {
            "code": "requests_no_project",
            "detail": "the agent has no project yet.",
        }
        assert zeta.closed

    run(check())


def test_inbox_detail_bounds_body_as_plain_text_and_handles_missing(monkeypatch):
    huge = "é" * (MAX_BODY_BYTES // 2 + 100)
    zeta = FakeZeta(
        {
            "state_inbox_detail": {
                "message": inbox_row(MSG_1),
                "body": huge,
                "truncated": False,
            }
        }
    )

    async def check():
        async with mounted(monkeypatch, zeta) as client:
            response = await client.get(f"/agent/api/requests/inbox/{MSG_1}")
            bad_id = await client.get("/agent/api/requests/inbox/not-hex")
        assert response.status_code == 200
        body = response.json()
        assert body["id"] == MSG_1
        assert body["origin"] == "relay"
        assert body["authority"] == "information"
        assert body["truncated"] is True
        assert len(body["body"].encode("utf-8")) <= MAX_BODY_BYTES
        assert body["body"].startswith("é")
        assert bad_id.status_code == 422
        assert bad_id.json()["code"] == "invalid"
        assert zeta.closed

    run(check())


def test_inbox_detail_rejects_non_relay_or_missing_as_404(monkeypatch):
    local_msg = inbox_row(MSG_LOCAL)
    local_msg.pop("origin")
    zeta = FakeZeta(
        {
            "state_inbox_detail": {
                "message": local_msg,
                "body": "local text",
                "truncated": False,
            }
        }
    )

    async def check():
        async with mounted(monkeypatch, zeta) as client:
            response = await client.get(f"/agent/api/requests/inbox/{MSG_LOCAL}")
        assert response.status_code == 404
        assert response.json() == {
            "code": "not_found",
            "detail": "request item not found.",
        }
        assert "local text" not in response.text
        assert zeta.closed

    run(check())

    missing_zeta = FakeZeta(
        {"state_inbox_detail": rejected(-32602, code="invalid_params")}
    )

    async def check_missing():
        async with mounted(monkeypatch, missing_zeta) as client:
            response = await client.get(f"/agent/api/requests/inbox/{MSG_1}")
        assert response.status_code == 404
        assert response.json()["code"] == "not_found"
        assert "raw zeta secret text" not in response.text
        assert missing_zeta.closed

    run(check_missing())


@pytest.mark.parametrize(
    ("error", "status", "code", "retryable"),
    [
        (
            rejected(-32005, code="state_unavailable", retryable=True),
            503,
            "requests_unavailable",
            True,
        ),
        (
            rejected(-32009, code="stale_state_snapshot", retryable=True),
            503,
            "requests_busy",
            True,
        ),
        (rejected(-32004, code="resource_busy"), 503, "requests_busy", True),
        (rejected(-32602, code="project_not_found"), 404, "not_found", None),
        (rejected(-32602, code="invalid_params"), 422, "invalid", None),
        (rejected(-32000, code="corrupt_state"), 503, "engine_unavailable", False),
        (
            Unavailable("socket down", "socket_unavailable"),
            503,
            "engine_unavailable",
            True,
        ),
    ],
)
def test_requests_maps_zeta_refusals_without_echoing_zeta_text(
    monkeypatch, error, status, code, retryable
):
    zeta = FakeZeta({"state_inbox": error})

    async def check():
        async with mounted(monkeypatch, zeta) as client:
            response = await client.get("/agent/api/requests")
        assert response.status_code == status
        body = response.json()
        assert body["code"] == code
        assert body["detail"] == body["detail"].lower()
        assert body.get("retryable") is retryable
        assert "raw zeta secret text" not in response.text
        assert zeta.closed

    run(check())


def test_connect_unavailable_maps_to_retryable_503(monkeypatch):
    async def check():
        async with mounted(monkeypatch, Unavailable("socket gone")) as client:
            response = await client.get("/agent/api/requests")
        assert response.status_code == 503
        assert response.json() == {
            "code": "engine_unavailable",
            "detail": "the agent engine is unavailable.",
            "retryable": True,
        }

    run(check())


@pytest.mark.parametrize(
    "bad_row",
    [
        inbox_row(trusted_assignment="true"),
        inbox_row(trusted_assignment=1),
        inbox_row(kind="execute_shell"),
        inbox_row(status="unknown"),
        inbox_row(message_id="not-a-hex-id"),
        inbox_row(sender=123),
        inbox_row(summary=None),
        inbox_row(has_body="yes"),
        inbox_row(created_ns=-1),
        inbox_row(created_ns="2026-01-01"),
        inbox_row(created_ns=10**30),
    ],
)
def test_shape_inbox_item_rejects_malformed_outside_input(bad_row):
    with pytest.raises((TypeError, ValueError, KeyError)):
        shape_inbox_item(bad_row)


@pytest.mark.parametrize(
    "bad_row",
    [
        attention_row(kind="unknown"),
        attention_row(status="weird"),
        attention_row(attention_id=""),
        attention_row(title=42),
        attention_row(requires_action=1),
        attention_row(session_id=99),
        attention_row(created_ns=-5),
    ],
)
def test_shape_attention_item_rejects_malformed_outside_input(bad_row):
    with pytest.raises((TypeError, ValueError, KeyError)):
        shape_attention_item(bad_row)


def test_shape_inbox_detail_rejects_mismatched_id_and_bad_body():
    with pytest.raises(ValueError):
        shape_inbox_detail(
            {"message": inbox_row(MSG_2), "body": "ok", "truncated": False}, MSG_1
        )
    with pytest.raises(TypeError):
        shape_inbox_detail(
            {"message": inbox_row(MSG_1), "body": 123, "truncated": False}, MSG_1
        )
    with pytest.raises(TypeError):
        shape_inbox_detail(
            {"message": inbox_row(MSG_1), "body": "ok", "truncated": "no"}, MSG_1
        )


def test_malformed_reply_from_zeta_maps_to_503_engine_unavailable(monkeypatch):
    zeta = FakeZeta(
        {
            "state_inbox": {
                "items": [inbox_row(trusted_assignment="true")],
                "next_cursor": None,
            },
            "state_attention": {"items": [], "next_cursor": None},
        }
    )

    async def check():
        async with mounted(monkeypatch, zeta) as client:
            response = await client.get("/agent/api/requests")
        assert response.status_code == 503
        assert response.json() == {
            "code": "engine_unavailable",
            "detail": "the agent engine is unavailable.",
            "retryable": False,
        }
        assert zeta.closed

    run(check())


def test_requests_endpoints_are_read_only(monkeypatch):
    zeta = FakeZeta({})

    async def check():
        async with mounted(monkeypatch, zeta) as client:
            assert (
                await client.post("/agent/api/requests", json={})
            ).status_code == 405
            assert (
                await client.delete(f"/agent/api/requests/inbox/{MSG_1}")
            ).status_code == 405
        assert zeta.calls == []

    run(check())
