import pytest


@pytest.fixture(autouse=True)
def _no_live_caddy_admin(monkeypatch):
    # 127.0.0.1:2019 is the live gateway's admin endpoint; tests must never reach it.
    monkeypatch.setenv("NM_CADDY_ADMIN_PORT", "off")
