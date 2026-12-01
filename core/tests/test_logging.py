import io
import json
import logging

from nm_core.logging import _JsonFormatter


def test_json_logging_preserves_tracebacks(caplog, monkeypatch):
    logger = logging.getLogger("test.core")
    caplog.set_level(logging.INFO, logger=logger.name)
    with io.StringIO() as stream, monkeypatch.context() as patch:
        handler = logging.StreamHandler(stream)
        handler.setFormatter(_JsonFormatter())
        patch.setattr(logger, "handlers", [handler])
        patch.setattr(logger, "propagate", False)

        try:
            raise ValueError("example failure")
        except ValueError:
            logger.exception("operation failed", stack_info=True)
        logger.warning("stack only", stack_info=True)
        logger.info("ordinary %s", "message")

        exception, stack, ordinary = map(json.loads, stream.getvalue().splitlines())

    assert "ValueError: example failure" in exception.get("traceback", "")
    traceback, stack_info = exception["traceback"].split(
        "\nStack (most recent call last):"
    )
    assert "in test_json_logging_preserves_tracebacks" in traceback
    assert "in test_json_logging_preserves_tracebacks" in stack_info
    assert set(exception) == {"time", "level", "logger", "message", "traceback"}
    assert exception["message"] == "operation failed"
    assert "in test_json_logging_preserves_tracebacks" in stack["traceback"]
    assert ordinary == {
        "time": ordinary["time"],
        "level": "INFO",
        "logger": "test.core",
        "message": "ordinary message",
    }
