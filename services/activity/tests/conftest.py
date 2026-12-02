import logging

import pytest


@pytest.fixture(autouse=True)
def _isolated_logs(monkeypatch, tmp_path):
    # The app lifespan calls configure_logging: keep its files out of ~/.neenmachine and
    # undo its handlers so later tests (caplog) see nm_core records again.
    monkeypatch.setenv("NM_LOG_DIR", str(tmp_path / "logs"))
    yield
    root = logging.getLogger("nm_core")
    for handler in root.handlers[:]:
        root.removeHandler(handler)
        handler.close()
    root.setLevel(logging.NOTSET)
    root.propagate = True
