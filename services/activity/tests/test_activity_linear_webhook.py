import asyncio
import hashlib
import hmac
import json
import socket
import threading
import time
from contextlib import closing
from datetime import UTC, datetime

import pytest
from nm_core.db import connect
from nm_svc_activity import linear_webhook, runner, store, webhooks
from nm_svc_activity.webhook_secrets import ProviderSecrets

ALPHA = b"SENTINEL-linear-alpha-current"
ALPHA_OLD = b"SENTINEL-linear-alpha-previous"
BETA = b"SENTINEL-linear-beta-current"
NOW = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
PATH = "/webhooks/linear"


def body(*, offset_ms=0):
    stamp = int(NOW.timestamp() * 1000) + offset_ms
    return json.dumps(
        {"action": "update", "type": "Issue", "webhookTimestamp": stamp}
    ).encode()


def raw(payload, *, key=ALPHA, delivery="0b6c9f9e-1", signature=None, extra=()):
    digest = signature or hmac.new(key, payload, hashlib.sha256).hexdigest()
    head = [
        f"POST {PATH} HTTP/1.1",
        "Host: x",
        f"Content-Length: {len(payload)}",
        f"Linear-Signature: {digest}",
        f"Linear-Delivery: {delivery}",
        "Linear-Event: Issue",
        *extra,
    ]
    return ("\r\n".join(head) + "\r\n\r\n").encode() + payload


async def send(port, data):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(data)
        await writer.drain()
        reply = await asyncio.wait_for(reader.read(), 10)
    finally:
        writer.close()
    return int(reply.split(b" ")[1])


@pytest.fixture
def ingress(monkeypatch):
    monkeypatch.delattr(socket.socket, "connect")
    store.initialize()
    woken = []
    monkeypatch.setattr(runner, "wake", woken.append)
    # Two workspaces, alpha just rotated: every secret the broker answers verifies.
    secrets = ProviderSecrets("linear", fetch=lambda: [ALPHA, ALPHA_OLD, BETA])
    secrets.refresh()
    route = linear_webhook.LinearRoute(secrets, now=lambda: NOW)
    served = webhooks.Ingress(
        webhooks.GitHubRoute(ProviderSecrets("github", fetch=list)), linear_route=route
    )

    def run(*requests):
        async def go():
            server = await served.serve()
            try:
                port = server.sockets[0].getsockname()[1]
                return [await send(port, request) for request in requests]
            finally:
                server.close()
                await server.wait_closed()

        return asyncio.run(asyncio.wait_for(go(), 30))

    return run, served, woken


def receipts():
    with closing(connect("activity")) as db:
        rows = db.execute("SELECT delivery_id FROM webhook_receipts ORDER BY 1")
        events = db.execute("SELECT count(*) FROM events").fetchone()[0]
        return [row[0] for row in rows], events


def test_signature_and_timestamp_are_checked_before_a_wake(ingress):
    run, served, woken = ingress
    fresh = body()
    statuses = run(
        raw(fresh, delivery="d-alpha"),
        raw(fresh, delivery="d-alpha"),  # Linear's retry: same delivery id
        raw(fresh, key=ALPHA_OLD, delivery="d-old"),  # signed before the rotation
        raw(fresh, key=BETA, delivery="d-beta"),  # the other workspace
        raw(fresh, key=b"wrong", delivery="d-wrong"),
        raw(fresh, signature="0" * 63 + "G", delivery="d-bad-hex"),
        raw(body(offset_ms=-61_000), delivery="d-stale"),  # captured and replayed
        raw(body(offset_ms=61_000), delivery="d-future"),
        raw(body(offset_ms=-59_000), delivery="d-late-ok"),
        raw(fresh, delivery="d-twice", extra=["Linear-Delivery: other"]),
    )
    assert statuses == [200, 200, 200, 200, 401, 401, 401, 401, 200, 400]
    assert receipts() == (
        ["linear:d-alpha", "linear:d-beta", "linear:d-late-ok", "linear:d-old"],
        0,
    ), "a wake stores no event itself; the poll does"
    assert woken == ["linear"] * 4, "each new verified delivery wakes, a retry not"
    counts = served.listener.counts()
    assert (counts["accepted"], counts["replayed"]) == (4, 1)
    status = json.dumps(served.status())
    assert all(secret.decode() not in status for secret in (ALPHA, ALPHA_OLD, BETA))
    assert served.status()["paths"][PATH] == {
        "secret": "set",
        "last_verified_at": "2026-12-30T12:00:00.000000Z",
    }
    with closing(connect("activity")) as db:
        newest = db.execute("SELECT max(received_at) FROM webhook_receipts").fetchone()
    restarted = linear_webhook.LinearRoute(ProviderSecrets("linear", fetch=list))
    assert restarted.last_verified() == newest[0], "a restart keeps the last delivery"


def test_no_secret_from_accounts_is_503_and_none_connected_is_401(monkeypatch):
    monkeypatch.delattr(socket.socket, "connect")
    store.initialize()
    unread = linear_webhook.LinearRoute(ProviderSecrets("linear", fetch=list))
    empty = ProviderSecrets("linear", fetch=list)
    empty.refresh()
    none = linear_webhook.LinearRoute(empty)

    async def go(route):
        server = await webhooks.Ingress(linear_route=route).serve()
        try:
            return await send(server.sockets[0].getsockname()[1], raw(body()))
        finally:
            server.close()
            await server.wait_closed()

    assert asyncio.run(go(unread)) == 503
    assert asyncio.run(go(none)) == 401
    assert receipts() == ([], 0)


def test_wake_is_debounced_and_a_wake_during_the_poll_runs_it_once_more(
    monkeypatch,
):
    store.initialize()
    monkeypatch.setitem(runner.WAKE_SECONDS, "linear", 0.2)
    monkeypatch.setattr(runner.detail, "warm", lambda events: None)
    started, release, runs = threading.Event(), threading.Event(), []

    def poll(cursor):  # the real runner path: run_poll and its per-source lock
        runs.append(time.monotonic())
        started.set()
        assert release.wait(10)
        return [], "2026-12-30T12:00:00Z"

    monkeypatch.setattr(runner.linear, "poll", poll)
    first = time.monotonic()
    for _ in range(5):  # one edit, several hooks: one poll
        runner.wake("linear")
    assert started.wait(5)
    assert len(runs) == 1 and 0.15 <= runs[0] - first < 2
    for _ in range(3):  # arrives while the poll runs: run again once
        runner.wake("linear")
    time.sleep(0.5)
    assert len(runs) == 1, "never two polls of one source at once"
    release.set()
    deadline = time.monotonic() + 5
    while len(runs) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    time.sleep(0.5)
    assert len(runs) == 2
