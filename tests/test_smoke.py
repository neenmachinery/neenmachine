from importlib import import_module
from importlib.util import find_spec


def test_core_imports():
    assert find_spec("nm_core") is not None, (
        "locked workspace sync must install nm_core"
    )
    import_module("nm_core")
