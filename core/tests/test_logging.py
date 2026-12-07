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


def test_service_log_line_is_written_once_and_rotates(capfd, monkeypatch, tmp_path):
    from nm_core.logging import configure_logging

    logs = tmp_path / "logs"
    logs.mkdir(mode=0o755)
    monkeypatch.setenv("NM_LOG_DIR", str(logs))
    logger = configure_logging("svc")
    assert logs.stat().st_mode & 0o777 == 0o700

    logger.info("only-once-marker")
    written = capfd.readouterr()
    sinks = [written.out, written.err, *(p.read_text() for p in logs.iterdir())]
    assert sum(sink.count("only-once-marker") for sink in sinks) == 1

    for _ in range(60):
        logger.info("x" * 100_000)
    sizes = {p.name: p.stat().st_size for p in logs.iterdir()}
    assert set(sizes) == {"svc.log", "svc.log.1"}
    assert max(sizes.values()) <= 5 * 1024 * 1024
