import asyncio
import hashlib
import hmac
import json
import os
import socket
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from nm_core.db import connect
from nm_core.webhooks import owned_paths
from nm_svc_activity import runner, store, webhooks
from nm_svc_activity.app import app
from nm_svc_activity.webhook_secrets import ProviderSecrets

SECRET = b"SENTINEL-github-webhook-secret-current"
PREVIOUS = b"SENTINEL-github-webhook-secret-previous"
REPO = "example-org/example-repo"
PATH = "/webhooks/github"


def post(port, path):
    """One raw POST to the listener; the reply's status code."""
    with socket.create_connection(("127.0.0.1", port), timeout=10) as conn:
        conn.sendall(
            f"POST {path} HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\n\r\n{{}}".encode()
        )
        reply = b""
        while chunk := conn.recv(4096):
            reply += chunk
    return int(reply.split(b" ")[1])


def test_lifespan_serves_the_public_paths(monkeypatch):
    # The listener is a loopback test target: undo the live-connection block.
    monkeypatch.delattr(socket.socket, "connect")
    port = int(os.environ["NM_ACTIVITY_WEBHOOK_PORT"])
    with TestClient(app) as client:
        paths = owned_paths("activity")
        assert paths == (
            PATH,
            "/webhooks/linear",
            "/webhooks/slack",
            "/webhooks/google",
        )
        # No accounts broker: GitHub, Linear, and Slack cannot read their secrets
        # yet (503; each provider delivers again later); Google has no secret (401).
        assert [post(port, path) for path in paths] == [503, 503, 503, 401]
        assert post(port, "/webhooks/linq") == 404
        assert post(port, "/activity/api/events") == 404
        status = client.get("/activity/api/webhooks").json()
        assert status["listener"] == "listening"
        assert status["paths"][PATH] == {
            "secret": "unavailable",
            "last_verified_at": None,
        }
        assert status["paths"]["/webhooks/linear"] == status["paths"][PATH]
        assert status["paths"]["/webhooks/slack"]["secret"] == "unavailable"
        assert status["counts"] == {
            "not_found": 2,
            "secret_unset": 3,
            "unauthorized": 1,
        }


def pull_closed(number=7):
    return json.dumps(
        {
            "action": "closed",
            "number": number,
            "pull_request": {
                "number": number,
                "title": "Add folders",
                "merged": False,
                "closed_at": "2026-12-01T03:00:00Z",
                "head": {"sha": "a" * 40},
                "base": {"ref": "main"},
            },
            "repository": {"full_name": REPO},
            "sender": {"login": "someone"},
        }
    ).encode()


def signed(body, *, key=SECRET, delivery="d-1", event="pull_request", extra=()):
    digest = hmac.new(key, body, hashlib.sha256).hexdigest()
    headers = [
        f"X-Hub-Signature-256: sha256={digest}",
        f"X-GitHub-Event: {event}",
        f"X-GitHub-Delivery: {delivery}",
        *extra,
    ]
    return headers


def raw(body, headers, *, method="POST", path=PATH, length=None):
    head = [f"{method} {path} HTTP/1.1", "Host: x"]
    head.append(f"Content-Length: {len(body) if length is None else length}")
    return ("\r\n".join(head + headers) + "\r\n\r\n").encode() + body


async def send(port, data):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(data)
        await writer.drain()
        reply = await asyncio.wait_for(reader.read(), 10)
    finally:
        writer.close()
    return int(reply.split(b" ")[1]), reply.partition(b"\r\n\r\n")[2]


def stored():
    with closing(connect("activity")) as db:
        events = db.execute("SELECT external_id FROM events ORDER BY id").fetchall()
        receipts = db.execute("SELECT delivery_id FROM webhook_receipts").fetchall()
    return [row[0] for row in events], [row[0] for row in receipts]


@pytest.fixture
def ingress(monkeypatch):
    monkeypatch.delattr(socket.socket, "connect")
    store.initialize()
    woken = []
    monkeypatch.setattr(runner, "wake", woken.append)
    route = webhooks.GitHubRoute(
        ProviderSecrets("github", fetch=lambda: [SECRET, PREVIOUS])
    )
    route.secrets.refresh()
    served = webhooks.Ingress(route)

    def run(*requests):
        async def go():
            server = await served.serve()
            try:
                return [
                    await send(server.sockets[0].getsockname()[1], r) for r in requests
                ]
            finally:
                server.close()
                await server.wait_closed()

        return asyncio.run(asyncio.wait_for(go(), 30))

    return run, served, woken


def test_signed_delivery_is_stored_once_and_rejections_are_constant(ingress):
    run, served, _ = ingress
    body = pull_closed()
    closed = f"pr:{REPO}#7:closed:2026-12-01T03:00:00.000000Z"
    replies = run(
        raw(body, signed(body)),
        raw(body, signed(body)),  # GitHub's redelivery: same delivery id
        raw(body, signed(body, key=PREVIOUS, delivery="d-2")),  # rotated: old secret
        raw(body, signed(body, key=b"wrong", delivery="d-3")),
        raw(body, signed(body)[1:]),  # no signature
        raw(body, signed(body, extra=[signed(body)[0]])),  # signature twice
        raw(body, [], length=1024 * 1024 + 1),
        raw(b"", [], method="GET"),
        raw(body, signed(body), path=PATH + "/x"),
    )
    assert [status for status, _ in replies] == [
        200,
        200,
        200,
        401,
        401,
        400,
        413,
        405,
        404,
    ]
    assert {text for _, text in replies[3:5]} == {b"unauthorized"}
    assert stored() == ([closed], ["d-1", "d-2"])
    counts = served.listener.counts()
    assert (counts["accepted"], counts["replayed"]) == (2, 1)
    assert counts["unauthorized"] == 2
    assert SECRET.decode() not in json.dumps(served.status())


def test_a_failure_before_the_commit_is_500_and_the_redelivery_stores_it(
    ingress, monkeypatch
):
    run, _, _ = ingress
    body = pull_closed()
    original = store.upsert_events

    def broken(db, events):
        original(db, events)
        raise OSError("disk")

    monkeypatch.setattr(store, "upsert_events", broken)
    assert [s for s, _ in run(raw(body, signed(body)))] == [500]
    assert stored() == ([], [])
    monkeypatch.setattr(store, "upsert_events", original)
    assert [s for s, _ in run(raw(body, signed(body)))] == [200]
    assert len(stored()[0]) == 1


def test_a_finished_ci_run_is_stored_with_the_poll_id_and_wakes_the_ci_poll(ingress):
    run, _, woken = ingress
    body = json.dumps(
        {
            "action": "completed",
            "workflow_run": {
                "id": 11,
                "run_attempt": 2,
                "name": "ci",
                "head_sha": "d" * 40,
                "head_branch": "main",
                "event": "push",
                "conclusion": "failure",
                "pull_requests": [],
                "updated_at": "2026-12-01T03:00:00Z",
            },
            "repository": {"full_name": REPO},
            "sender": {"login": "someone"},
        }
    ).encode()
    assert [s for s, _ in run(raw(body, signed(body, event="workflow_run")))] == [200]
    assert stored()[0] == [f"ci:{REPO}:11:2"]
    assert woken == ["github"]


def test_a_token_in_a_delivered_title_is_stored_redacted(ingress):
    run, _, _ = ingress
    canary = "ghp_" + "Canary9" * 6
    body = pull_closed().replace(b"Add folders", f"Add folders {canary}".encode())
    assert [s for s, _ in run(raw(body, signed(body)))] == [200]
    with closing(connect("activity")) as db:
        rows = db.execute("SELECT title, url, extra FROM events").fetchall()
    assert len(rows) == 1
    assert canary not in json.dumps([list(row) for row in rows])
    assert "[redacted]" in rows[0][0]
