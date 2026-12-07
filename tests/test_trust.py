import asyncio
import logging
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from nm_core.web import install_guard
from nm_svc_tasks import app as tasks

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
def test_install_guard_guards_mutations(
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
    install_guard(app, "trust", origin_exempt_paths=frozenset({"/hook"}))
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


def test_same_origin_post_reaches_tasks(monkeypatch):
    monkeypatch.setenv("NM_ALLOWED_LOGINS", LOGIN[1])
    create = Mock(return_value={"key": "NM"})
    monkeypatch.setattr(tasks.storage, "create_project", create)
    assert (
        request_status(
            tasks.app,
            "POST",
            "/tasks/api/projects",
            [ORIGIN, SAME_ORIGIN, LOGIN, ("content-type", "application/json")],
            b'{"key":"NM","name":"neenmachine"}',
        )
        == 201
    )
    create.assert_called_once()
