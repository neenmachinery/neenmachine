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
