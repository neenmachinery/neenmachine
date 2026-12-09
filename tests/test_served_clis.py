import ast
from pathlib import Path

import pytest

CLIS = sorted((Path(__file__).resolve().parents[1] / "web/public").glob("*/cli"))


def test_every_served_cli_is_found():
    assert CLIS, "no served CLIs found under web/public/*/cli"


@pytest.mark.parametrize("cli", CLIS, ids=lambda p: p.parent.name)
def test_served_cli_parses_as_python_3_11(cli):
    # Served CLIs run on the client's Python 3.11+; repo code targets newer syntax.
    ast.parse(cli.read_text(encoding="utf-8"), feature_version=(3, 11))
