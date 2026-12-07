from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[3] / "web"


@pytest.fixture(autouse=True, scope="session")
def _web_dependencies():
    # The board renderer runs bun over web/src, which needs the locked web packages.
    if not (WEB / "node_modules").is_dir():
        pytest.exit("run bun install --frozen-lockfile in web/", returncode=1)
