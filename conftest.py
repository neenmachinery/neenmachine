import logging

import pytest


@pytest.fixture(autouse=True)
def _no_live_caddy_admin(monkeypatch):
    # 127.0.0.1:2019 is the live gateway's admin endpoint; tests must never reach it.
    monkeypatch.setenv("NM_CADDY_ADMIN_PORT", "off")


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch, tmp_path_factory):
    # Keep app logs and data out of ~/.neenmachine, then undo configure_logging's
    # handlers so later tests (caplog) see nm_core records again.
    state = tmp_path_factory.mktemp("nm-state")
    monkeypatch.setenv("NM_LOG_DIR", str(state / "logs"))
    monkeypatch.setenv("NM_DATA_DIR", str(state / "data"))
    yield
    root = logging.getLogger("nm_core")
    for handler in root.handlers[:]:
        root.removeHandler(handler)
        handler.close()
    root.setLevel(logging.NOTSET)
    root.propagate = True
