import asyncio
import logging
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from nm_core.web import mount_ui
from nm_svc_tts.app import app as tts_app

HOST = ("host", "machine.example.invalid")
ORIGIN = ("origin", "https://machine.example.invalid")
OTHER_ORIGIN = ("origin", "https://elsewhere.example.invalid")
LOGIN = ("tailscale-user-login", "owner@example.invalid")
OTHER_LOGIN = ("tailscale-user-login", "other@example.invalid")
SAME_ORIGIN = ("sec-fetch-site", "same-origin")
CROSS_SITE = ("sec-fetch-site", "cross-site")


@pytest.mark.parametrize(
    ("method", "headers", "allowlist", "path", "status", "log_missing"),
    [
        ("POST", [OTHER_LOGIN], True, "/mutate", 403, False),
        ("POST", [LOGIN, OTHER_LOGIN], True, "/mutate", 403, False),
        ("POST", [("tailscale-user-name", "Fake")], True, "/mutate", 403, False),
        ("POST", [OTHER_ORIGIN, SAME_ORIGIN], True, "/mutate", 403, False),
        ("POST", [ORIGIN, CROSS_SITE], True, "/mutate", 403, False),
        ("PUT", [("origin", "null")], True, "/mutate", 403, False),
        ("PATCH", [CROSS_SITE], True, "/mutate", 403, False),
        ("DELETE", [ORIGIN, OTHER_ORIGIN], True, "/mutate", 403, False),
        ("POST", [ORIGIN, SAME_ORIGIN, LOGIN], True, "/mutate", 200, False),
        ("POST", [ORIGIN, LOGIN], True, "/mutate", 200, False),
        ("POST", [("sec-fetch-site", "none"), LOGIN], True, "/mutate", 200, False),
        ("GET", [OTHER_ORIGIN, OTHER_LOGIN], True, "/mutate", 200, False),
        ("POST", [], True, "/mutate", 200, True),
        ("POST", [OTHER_LOGIN], False, "/mutate", 200, False),
        ("POST", [OTHER_ORIGIN], False, "/mutate", 403, False),
        ("POST", [OTHER_ORIGIN, LOGIN], True, "/hook", 200, False),
        ("POST", [OTHER_ORIGIN, OTHER_LOGIN], True, "/hook", 403, False),
    ],
)
def test_mount_ui_guards_mutations(
    method, headers, allowlist, path, status, log_missing, monkeypatch, tmp_path, caplog
):
    monkeypatch.setenv("NM_HOME", str(tmp_path))
    monkeypatch.setenv("NM_ALLOWED_LOGINS", "")
    monkeypatch.delenv("NM_ALLOWED_LOGINS")
    if allowlist:
        (tmp_path / ".env").write_text(
            "NM_ALLOWED_LOGINS=' , owner@example.invalid, spare@example.invalid '\n"
        )
    caplog.set_level(logging.INFO, logger="nm_core.trust")
    app = FastAPI()
    mount_ui(app, "/", tmp_path, origin_exempt_paths=frozenset({"/hook"}))
    seen = []

    @app.api_route(
        "/mutate",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        include_in_schema=False,
    )
    @app.post("/hook")
    async def route():
        seen.append(True)
        return {"ok": True}

    assert request_status(app, method, path, headers) == status
    assert bool(seen) == (status == 200)
    assert (
        "Mutation allowed without Tailscale user identity" in caplog.text
    ) == log_missing


def request_status(app, method, path, headers, body=b""):
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    messages = []

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "scheme": "http",
        "query_string": b"",
        "method": method,
        "path": path,
        "headers": [(key.encode(), value.encode()) for key, value in [HOST, *headers]],
    }
    asyncio.run(asyncio.wait_for(app(scope, receive, send), 5))
    assert messages[0]["type"] == "http.response.start"
    return messages[0]["status"]


def test_same_origin_synthesis_post_reaches_tts(monkeypatch):
    monkeypatch.setenv("NM_ALLOWED_LOGINS", LOGIN[1])
    synth = Mock()
    synth.synthesize.return_value = b"test audio"
    monkeypatch.setattr(tts_app.state, "synth", synth, raising=False)
    assert (
        request_status(
            tts_app,
            "POST",
            "/tts/api/synthesize",
            [ORIGIN, SAME_ORIGIN, LOGIN, ("content-type", "application/json")],
            b'{"text":"Hello","voice":"af_heart"}',
        )
        == 200
    )
    synth.synthesize.assert_called_once_with("Hello", "af_heart", 1.0, "wav")
