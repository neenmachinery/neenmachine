import logging
import os
import socket
import sys

import pytest


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch, tmp_path_factory):
    # Keep app logs, data, and .env out of the host: drop inherited NM_* settings,
    # then undo configure_logging's handlers so later tests (caplog) see
    # nm_core records again.
    for name in [n for n in os.environ if n.startswith("NM_")]:
        monkeypatch.delenv(name)
    # 127.0.0.1:2019 is the live gateway's admin endpoint; tests must never reach it.
    monkeypatch.setenv("NM_CADDY_ADMIN_PORT", "off")
    state = tmp_path_factory.mktemp("nm-state")
    monkeypatch.setenv("NM_HOME", str(state))
    monkeypatch.setenv("NM_LOG_DIR", str(state / "logs"))
    monkeypatch.setenv("NM_DATA_DIR", str(state / "data"))
    # The agent's fleet client must never reach the operator's own zeta serve.
    monkeypatch.setenv("NM_AGENT_FLEET_SOCKET", str(state / "no-fleet.sock"))
    # Lifespans bind the webhook listeners: never the live default ports, which a
    # test run during a deploy could otherwise take from the live services.
    for name in ("NM_AGENT_WEBHOOK_PORT", "NM_ACTIVITY_WEBHOOK_PORT"):
        monkeypatch.setenv(name, str(_free_port()))
    # The agent's redactor caches private values at app startup; a lifespan in
    # one test must not leak them into the next test on the same worker.
    redaction = sys.modules.get("nm_svc_agent.redaction")
    if redaction is not None:
        monkeypatch.setattr(redaction, "_private", ())
    yield
    root = logging.getLogger("nm_core")
    for handler in root.handlers[:]:
        root.removeHandler(handler)
        handler.close()
    root.setLevel(logging.NOTSET)
    root.propagate = True
