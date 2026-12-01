import asyncio
from contextlib import closing
from threading import current_thread

from fastapi import Request
from nm_core.db import connect


def test_lifespan_renders_persisted_heartbeat_and_stops_scheduler(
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
        request = Request({"type": "http", "path": "/hello", "headers": []})
        async with hello.app.router.lifespan_context(hello.app):
            assert b"not yet run" in hello.page(request).body
            hello.heartbeat()
            with closing(connect("hello")) as db:
                [(recorded_at,)] = db.execute("SELECT recorded_at FROM heartbeats")
            response = hello.page(request)
            assert response.context["last_run"] == recorded_at
            assert f'<time datetime="{recorded_at}">{recorded_at}</time>'.encode() in (
                response.body
            )

    asyncio.run(exercise())
    assert len(stopped) == 1
    assert not stopped[0].is_alive()
