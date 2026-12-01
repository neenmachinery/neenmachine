import asyncio
from runpy import run_path
from threading import Event

import pytest
from nm_core.runs import Runs
from nm_platform.scaffold import create


@pytest.fixture
def generated_service(tmp_path, monkeypatch):
    monkeypatch.setenv("NM_HOME", str(tmp_path))
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path / "data"))
    directory = tmp_path / "services" / "digest"
    directory.parent.mkdir()
    create(directory, tmp_path, "digest", 8123, [])
    module = run_path(str(directory / "src" / "nm_svc_digest" / "app.py"))
    return module["app"], Runs(module["manifest"])


def test_generated_lifespan_waits_for_reconciliation(generated_service, monkeypatch):
    app, runs = generated_service
    interrupted_id = runs.queue("manual")
    reconcile = Runs.reconcile_interrupted
    release = Event()

    @app.post("/digest/run")
    def manual_run():
        run_id = runs.queue("manual")
        runs.transition(run_id, "running")
        return run_id

    async def exercise():
        loop = asyncio.get_running_loop()
        reconciling = asyncio.Event()

        def gated_reconcile(self):
            loop.call_soon_threadsafe(reconciling.set)
            assert release.wait(10), "reconciliation gate was not released"
            reconcile(self)

        monkeypatch.setattr(Runs, "reconcile_interrupted", gated_reconcile)
        lifespan = app.router.lifespan_context(app)
        startup = asyncio.create_task(lifespan.__aenter__())
        try:
            try:
                await asyncio.wait_for(reconciling.wait(), 5)
                assert not startup.done(), (
                    "lifespan yielded before reconciliation committed"
                )
            finally:
                release.set()
                await asyncio.wait_for(startup, 5)
            run_id = await asyncio.to_thread(manual_run)
            await asyncio.to_thread(runs.transition, run_id, "succeeded")
            assert [(run.id, run.status) for run in runs.recent()] == [
                (run_id, "succeeded"),
                (interrupted_id, "failed"),
            ]
        finally:
            await asyncio.wait_for(lifespan.__aexit__(None, None, None), 5)

    asyncio.run(exercise())


def test_generated_lifespan_propagates_reconciliation_error(
    generated_service, monkeypatch
):
    app, _ = generated_service

    def fail(self):
        raise RuntimeError("synthetic reconciliation failure")

    async def serve():
        async with app.router.lifespan_context(app):
            pytest.fail("lifespan yielded after reconciliation failed")

    monkeypatch.setattr(Runs, "reconcile_interrupted", fail)
    with pytest.raises(RuntimeError, match="synthetic reconciliation failure"):
        asyncio.run(asyncio.wait_for(serve(), 5))
