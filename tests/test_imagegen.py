"""The image generation MCP server (`nm_svc_agent.imagegen`), network stubbed."""

from __future__ import annotations

import base64
import io
import json
import stat
from urllib.error import HTTPError, URLError

import pytest
from nm_svc_agent import imagegen

KEY = "sk-test-secret-key"
PNG = imagegen.PNG_SIGNATURE + b"\x00" * 32


class Response:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def read(self, limit: int = -1) -> bytes:
        return self.body if limit < 0 else self.body[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *exc: object) -> None:
        return None


@pytest.fixture
def api(monkeypatch):
    """Stub urlopen; `api.reply` is a body (bytes) or an exception to raise."""
    calls = []

    class Api:
        reply: bytes | Exception = json.dumps(
            {"data": [{"b64_json": base64.b64encode(PNG).decode()}]}
        ).encode()

    def urlopen(request, timeout):
        calls.append((request, timeout))
        if isinstance(Api.reply, Exception):
            raise Api.reply
        return Response(Api.reply)

    monkeypatch.setattr(imagegen, "urlopen", urlopen)
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    Api.calls = calls
    return Api


def run(tmp_path, *messages, raw: bytes = b""):
    lines = raw + b"".join(json.dumps(m).encode() + b"\n" for m in messages)
    out = io.BytesIO()
    imagegen.serve(
        io.BytesIO(lines), out, out_dir=tmp_path / "images", model="test-model"
    )
    return [json.loads(line) for line in out.getvalue().splitlines()]


def call(arguments, request_id=1):
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": "generate_image", "arguments": arguments},
    }


def test_initialize_and_tools_list(tmp_path):
    replies = run(
        tmp_path,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "ping"},
        {"jsonrpc": "2.0", "id": 4, "method": "nope"},
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "initialize",
            "params": {"protocolVersion": "1999-01-01"},
        },
    )
    assert [r["id"] for r in replies] == [1, 2, 3, 4, 5]
    assert replies[0]["result"] == {
        "protocolVersion": "2025-06-18",
        "capabilities": {"tools": {}},
        "serverInfo": {"name": "nm-imagegen", "version": "1"},
    }
    (tool,) = replies[1]["result"]["tools"]
    assert tool["name"] == "generate_image"
    assert tool["inputSchema"]["required"] == ["prompt"]
    assert tool["inputSchema"]["additionalProperties"] is False
    assert replies[2]["result"] == {}
    assert replies[3]["error"]["code"] == -32601
    assert replies[4]["result"]["protocolVersion"] == imagegen.PROTOCOL_VERSIONS[0]


def test_generate_saves_private_png(tmp_path, api):
    api.reply = json.dumps(
        {
            "data": [
                {"b64_json": base64.b64encode(PNG).decode(), "revised_prompt": "a cat"}
            ]
        }
    ).encode()
    (reply,) = run(tmp_path, call({"prompt": " cat ", "size": "1024x1024"}))
    result = reply["result"]
    assert result["isError"] is False
    first, second = result["content"][0]["text"].split("\n")
    assert second == "revised prompt: a cat"
    saved = (tmp_path / "images").iterdir()
    (path,) = list(saved)
    assert first == f"saved {path}" and path.is_absolute()
    assert path.name.startswith("img-") and path.suffix == ".png"
    assert path.read_bytes() == PNG
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    ((request, timeout),) = api.calls
    assert timeout == imagegen.TIMEOUT_SECONDS
    assert request.full_url == imagegen.API_URL
    assert json.loads(request.data) == {
        "model": "test-model",
        "n": 1,
        "prompt": "cat",
        "size": "1024x1024",
    }
    assert request.get_header("Authorization") == f"Bearer {KEY}"


def test_missing_key_is_a_tool_error_without_network(tmp_path, api, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "  ")
    (reply,) = run(tmp_path, call({"prompt": "cat"}))
    assert reply["result"]["isError"] is True
    assert reply["result"]["content"][0]["text"] == "OPENAI_API_KEY is not set"
    assert api.calls == []


@pytest.mark.parametrize(
    "reply,text",
    [
        (
            HTTPError(
                imagegen.API_URL,
                400,
                "Bad Request",
                {},
                io.BytesIO(
                    json.dumps(
                        {"error": {"message": f"rejected by safety system {KEY}"}}
                    ).encode()
                ),
            ),
            "openai error 400: rejected by safety system [redacted]",
        ),
        (
            HTTPError(imagegen.API_URL, 502, "Bad Gateway", {}, io.BytesIO(b"<html>")),
            "openai error 502",
        ),
        (URLError(TimeoutError()), "openai request failed: TimeoutError"),
        (b'{"data": [{"b64_json": "not base64!"}]}', "openai response had no image"),
        (
            json.dumps({"data": [{"b64_json": base64.b64encode(b"GIF89a").decode()}]}),
            "openai response was not a PNG",
        ),
    ],
)
def test_failures_are_tool_errors(tmp_path, api, reply, text):
    api.reply = reply.encode() if isinstance(reply, str) else reply
    (result,) = run(tmp_path, call({"prompt": "cat"}))
    assert result["result"] == {
        "content": [{"type": "text", "text": text}],
        "isError": True,
    }
    assert KEY not in json.dumps(result)
    assert not (tmp_path / "images").exists()


def test_bad_input_gets_errors_and_the_loop_goes_on(tmp_path, api):
    replies = run(
        tmp_path,
        call({"prompt": "   "}, 1),
        call({"prompt": "cat", "style": "vivid"}, 2),
        call({"prompt": "cat", "quality": "ultra"}, 3),
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "x"}},
        {"jsonrpc": "2.0", "id": 5, "method": "ping"},
        raw=b"{not json\n[1, 2]\n",
    )
    assert [(r["id"], r.get("error", {}).get("code")) for r in replies] == [
        (None, -32700),
        (None, -32600),
        (1, -32602),
        (2, -32602),
        (3, -32602),
        (4, -32602),
        (5, None),
    ]
    assert api.calls == []
