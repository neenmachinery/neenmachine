"""NM-257 `location.current`: a GET-only read of the Linq Find My share.

Synthetic values only: coordinates near 0,0 and sentinel place names.
"""

import json
import logging
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nm_core.manifest import discover
from nm_core.web import REPO_ROOT
from nm_svc_agent import imessage, location
from nm_svc_agent.imessage import SendDisabled
from nm_svc_agent.registry import Registry
from nm_svc_agent.steps import Call, detail, view
from nm_svc_agent.tools import MCP_PATH, Tools

KEY = "sk-SENTINEL-KEY-7f3a"
LINE = "+15555550100"
SENDER = "+15555550199"
CHAT = "c0ffee00-1111-4222-8333-444455556666"
LOCALITY = "SENTINEL-LOCALITY"
ADDRESS = "SENTINEL-ADDRESS 1"
LAT, LON = 0.00123, -0.00456  # rounded: 0.001, -0.005
ENV = {
    "LINQ_API_KEY": KEY,
    "LINQ_FROM_NUMBER": LINE,
    "NM_AGENT_IMESSAGE_ALLOWED_SENDERS": SENDER,
}
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
PRIVATE = (
    KEY,
    LINE,
    SENDER,
    CHAT,
    LOCALITY,
    ADDRESS,
    "0.00123",
    "0.00456",
    "0.001",
    "0.005",
)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("real network")

    monkeypatch.setattr(imessage, "HTTPSConnection", refuse)


class Fake:
    """Answers by path and records every call."""

    def __init__(self, location=None, *, chats=None, status=200):
        self.location = location
        self.chats = [chat()] if chats is None else chats
        self.status = status
        self.calls = []

    def __call__(self, method, target, body, headers):
        self.calls.append((method, target, body))
        if "/location" in target:
            payload = self.location
            if self.status != 200:
                payload = {"success": False, "error": {"status": self.status}}
            return self.status, {}, json.dumps(payload).encode()
        return 200, {}, json.dumps({"chats": self.chats, "next_cursor": None}).encode()


def chat():
    return {
        "id": CHAT,
        "is_group": False,
        "handles": [
            {"handle": LINE, "is_me": True},
            {"handle": SENDER, "is_me": False},
        ],
    }


def feature(**properties):
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [LON, LAT]},
        "properties": {
            "handle": SENDER,
            "locality": LOCALITY,
            "address": ADDRESS,
            "updated_at": "2026-12-18T11:58:20Z",
        }
        | properties,
    }


def body(*features):
    return {
        "success": True,
        "data": {"type": "FeatureCollection", "features": list(features)},
    }


def read(fake, env=ENV):
    return location.current(environ=env, transport=fake, now=lambda: NOW)


def test_fix_is_rounded_with_age_from_one_get_of_the_chat_location():
    fake = Fake(body(feature()))
    assert read(fake) == {
        "age_s": 100,
        "lat": 0.001,
        "lon": -0.005,
        "locality": LOCALITY,
        "address": ADDRESS,
    }
    assert [(m, t.split("?")[0], b) for m, t, b in fake.calls] == [
        ("GET", "/api/partner/v3/chats", None),
        ("GET", f"/api/partner/v3/chats/{CHAT}/location", None),
    ]


def test_missing_place_and_time_are_none_and_other_sharers_are_ignored():
    other = feature(handle="+15555550111")
    other["geometry"]["coordinates"] = [10, 10]
    bare = {"type": "Feature", "geometry": feature()["geometry"]}
    bare["properties"] = {"handle": SENDER}
    assert read(Fake(body(other, bare))) == {
        "age_s": None,
        "lat": 0.001,
        "lon": -0.005,
        "locality": None,
        "address": None,
    }


@pytest.mark.parametrize(
    "fake",
    [
        Fake(body()),
        Fake(body(feature(handle="someone@example.com"))),
        Fake(chats=[]),
    ],
    ids=["no-share", "other-handle", "no-chat"],
)
def test_no_share_or_no_fix_is_a_none_result_not_an_error(fake):
    result = read(fake)
    assert result["none"] is True and isinstance(result["reason"], str)
    assert "error" not in result


@pytest.mark.parametrize(
    "response",
    [
        {"data": body()["data"]},
        {"success": True, "data": {"type": "FeatureCollection"}},
        body({"type": "Feature"}),
        body(feature() | {"geometry": {"type": "Point", "coordinates": [LON]}}),
        body(feature() | {"geometry": {"type": "Point", "coordinates": [LON, 91]}}),
        body(feature() | {"geometry": {"type": "Point", "coordinates": [True, 0]}}),
        body(feature(updated_at="yesterday")),
        body(feature(locality=7)),
        body(feature(handle=None)),
        [],
    ],
)
def test_malformed_response_is_refused(response):
    assert read(Fake(response)) == {"error": "linq_unavailable"}


@pytest.mark.parametrize("status", [401, 403, 404])
def test_linq_error_is_a_tool_error(status):
    assert read(Fake(body(feature()), status=status)) == {"error": "linq_unavailable"}


def test_missing_config_is_a_tool_error():
    fake = Fake(body(feature()))
    assert read(fake, env={}) == {"error": "location_not_configured"}
    assert fake.calls == []


def test_location_client_cannot_issue_a_non_get():
    fake = Fake()
    config = imessage.Config.from_env(ENV)
    client = location._Client(
        config, transport=location._get_only(fake), allow_send=False
    )
    with pytest.raises(SendDisabled):
        client.send_text(CHAT, "x", "key")
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        with pytest.raises(SendDisabled):
            client._request(method, "location", f"/chats/{CHAT}/location")
        with pytest.raises(SendDisabled):
            location._get_only(fake)(method, "/x", None, {})
    with pytest.raises(SendDisabled):
        location._get_only(fake)("GET", "/x", b"{}", {})
    assert fake.calls == []


def test_logs_of_a_read_carry_no_coordinate_place_or_id(caplog):
    caplog.set_level(logging.DEBUG, logger="nm_core")
    read(Fake(body(feature())))
    read(Fake(body(feature()), status=401))
    read(Fake(body()))
    assert caplog.records
    for value in PRIVATE:
        assert value not in caplog.text


def test_step_rows_show_read_location_and_no_value():
    result = read(Fake(body(feature())))
    call = Call(
        0,
        "c1",
        "nm__nm_query",
        {"resource": "location.current", "params": {}},
        False,
        "done",
        {
            "content": json.dumps(result),
            "started_at": "2026-12-18T12:00:00+00:00",
            "ended_at": "2026-12-18T12:00:01+00:00",
        },
    )
    shown, stored = view(call), detail(call)
    assert shown["result"] == "read location" and shown["duration_ms"] == 1000
    assert json.loads(stored)["result"]["text"] == "read location"
    for value in PRIVATE:
        assert value not in json.dumps(shown) + stored
    other = Call(
        0, "c2", "nm__nm_query", {"resource": "projects.list"}, False, "done", {}
    )
    assert view(replace(other, result={"content": "kept"}))["result"] == "kept"


def test_resource_is_registered_described_and_served_through_mcp(monkeypatch):
    manifests = {m.name: m for m in discover(REPO_ROOT)}
    registry = Registry(manifests)
    assert registry.is_query("location.current")
    assert not registry.is_write("location.current")
    described = registry.describe("location.current")
    assert described["kind"] == "query"
    assert described["params_schema"] == {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    }
    fake = Fake(body(feature()))
    monkeypatch.setattr(
        location, "current", partial(location.current, environ=ENV, transport=fake)
    )
    tools = Tools(manifests)
    app = FastAPI()
    app.post(MCP_PATH)(tools.endpoint)
    headers = tools.begin_main("test", None)[0]["headers"]

    def call(tool, **args):
        frame = {"id": 1, "jsonrpc": "2.0", "method": "tools/call"}
        frame["params"] = {"name": tool, "arguments": args}
        result = client.post(MCP_PATH, json=frame).json()["result"]
        return result["isError"], json.loads(result["content"][0]["text"])

    with TestClient(app, headers=headers) as client:
        assert call("nm_describe", name="location.current") == (False, described)
        error, value = call("nm_query", resource="location.current", params={})
        assert not error and value["lat"] == 0.001 and value["lon"] == -0.005
        error, value = call("nm_query", resource="location.current", params={"x": 1})
        assert error and value["error"]["code"] == "invalid_params"
        error, value = call("nm_write", action="location.current", params={})
        assert error and value["error"]["hint"] == "Use nm_query."
    monkeypatch.setattr(
        location,
        "current",
        partial(location.current.func, environ=ENV, transport=Fake(status=401)),
    )
    with TestClient(app, headers=headers) as client:
        error, value = call("nm_query", resource="location.current", params={})
        assert error and value["error"]["code"] == "linq_unavailable"


def test_location_has_no_gateway_route():
    from nm_svc_agent.app import app

    assert not any("location" in getattr(r, "path", "") for r in app.routes)
