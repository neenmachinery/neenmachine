import asyncio
from contextlib import closing
from threading import current_thread

from nm_core.db import connect


def test_lifespan_reports_persisted_heartbeat_and_stops_scheduler(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("NM_HOME", str(tmp_path))
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    from nm_svc_hello import app as hello

    stopped = []

    def wait_for_shutdown(manifest, stop, *, ready):
        ready.set_result(None)
        if stop.wait(5):
            stopped.append(current_thread())

    monkeypatch.setattr(hello, "run_scheduler", wait_for_shutdown)
    monkeypatch.setattr(hello, "configure_logging", lambda service: None)

    async def exercise():
        async with hello.app.router.lifespan_context(hello.app):
            assert hello.status()["last_run"] is None
            hello.heartbeat()
            with closing(connect("hello")) as db:
                [(recorded_at,)] = db.execute("SELECT recorded_at FROM heartbeats")
            assert hello.status()["last_run"] == recorded_at

    asyncio.run(exercise())
    assert len(stopped) == 1
    assert not stopped[0].is_alive()
