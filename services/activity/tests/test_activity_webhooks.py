import os
import socket

from fastapi.testclient import TestClient
from nm_core.webhooks import owned_paths
from nm_svc_activity.app import app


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


def test_lifespan_serves_the_public_paths_unconfigured(monkeypatch):
    # The listener is a loopback test target: undo the live-connection block.
    monkeypatch.delattr(socket.socket, "connect")
    port = int(os.environ["NM_ACTIVITY_WEBHOOK_PORT"])
    with TestClient(app):
        paths = owned_paths("activity")
        assert paths == (
            "/webhooks/github",
            "/webhooks/linear",
            "/webhooks/slack",
            "/webhooks/google",
        )
        # Slack is served: with no accounts broker to read its secrets from it
        # answers 503, so Slack retries; the others are not served yet (401).
        assert [post(port, path) for path in paths] == [401, 401, 503, 401]
        assert post(port, "/webhooks/linq") == 404
        assert post(port, "/activity/api/events") == 404
