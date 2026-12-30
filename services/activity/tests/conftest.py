import json
import shutil
import socket
import socketserver
import tempfile
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest
from nm_core import accounts

_connect = socket.socket.connect


@pytest.fixture(autouse=True)
def _block_live_connections(monkeypatch):
    def blocked(sock, address):
        # Unix sockets reach only test stand-ins: the broker path below is per test.
        if sock.family == socket.AF_UNIX:
            return _connect(sock, address)
        # Pollers catch connection errors; fail the test instead of simulating downtime.
        pytest.fail(
            f"activity test attempted a live connection to {address!r}; stub it"
        )

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)


@pytest.fixture(autouse=True)
def _private_webhook_port(monkeypatch):
    # The lifespan binds the webhook listener: never the live default port.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setenv("NM_ACTIVITY_WEBHOOK_PORT", str(port))


@pytest.fixture(autouse=True)
def _private_broker(monkeypatch):
    """Point the accounts client at a per-test socket path (AF_UNIX paths are short)."""
    root = Path(tempfile.mkdtemp(prefix="nm-broker-"))
    monkeypatch.setattr(accounts, "socket_path", lambda **_: root / "broker.sock")
    accounts._cache.clear()
    yield root
    accounts._cache.clear()
    shutil.rmtree(root, ignore_errors=True)


class StandInBroker:
    """A stand-in accounts broker: Linear workspaces mapped to their keys."""

    def __init__(self, path: Path, keys: dict[str, str]) -> None:
        self.keys = keys
        self.requests: list[tuple[str, str, dict | None]] = []
        broker = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                broker.requests.append(("GET", self.path, None))
                self._reply(
                    200,
                    {
                        "key": "ok",
                        "connections": [
                            {
                                "provider": "linear",
                                "account": name,
                                "status": "connected",
                            }
                            for name in broker.keys
                        ],
                    },
                )

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                broker.requests.append(("POST", self.path, body))
                key = broker.keys.get(body.get("account"))
                if key is None:
                    self._reply(404, {"error": "not_connected"})
                    return
                self._reply(
                    200,
                    {
                        "access_token": key,
                        "expires_at": None,
                        "scopes": [],
                        "account": body["account"],
                    },
                )

            def _reply(self, status, payload):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = socketserver.ThreadingUnixStreamServer(str(path), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def linear_broker(_private_broker):
    """Start a stand-in broker; call it with {workspace: key}."""
    started = []

    def start(keys: dict[str, str]) -> StandInBroker:
        broker = StandInBroker(_private_broker / "broker.sock", keys)
        started.append(broker)
        return broker

    start.started = started
    yield start
    for broker in started:
        broker.close()
