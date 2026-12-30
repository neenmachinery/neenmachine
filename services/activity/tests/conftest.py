import socket

import pytest


@pytest.fixture(autouse=True)
def _block_live_connections(monkeypatch):
    def blocked(sock, address):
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
