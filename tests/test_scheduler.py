import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from types import ModuleType

import pytest
from nm_core.db import connect
from nm_core.manifest import Manifest, Schedule
from nm_core.runs import Runs
from nm_core.scheduler import run_scheduler


def test_scheduler_records_runs_and_continues_after_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_TZ", "UTC")
    stop = Event()
    now = datetime(2024, 1, 1, tzinfo=UTC)
    first = now + timedelta(minutes=1)
    second = now + timedelta(minutes=2)
    calls = []

    def advance(seconds: float) -> bool:
        nonlocal now
        assert now < second
        assert seconds == 60
        now += timedelta(seconds=seconds)
        return False

    def fail():
        calls.append("fail")
        raise RuntimeError("synthetic confidential exception message")

    def succeed():
        calls.append("succeed")
        stop.set()
        return "synthetic confidential callback result"

    jobs = ModuleType("scheduler_test_jobs")
    jobs.fail = fail
    jobs.succeed = succeed
    monkeypatch.setitem(sys.modules, jobs.__name__, jobs)
    monkeypatch.setattr(stop, "wait", advance)
    manifest = Manifest(
        "digest",
        "/digest",
        8123,
        tmp_path,
        schedule=(
            Schedule("failing", "1 * * * *", f"{jobs.__name__}:fail"),
            Schedule("healthy", "2 * * * *", f"{jobs.__name__}:succeed"),
        ),
    )

    run_scheduler(manifest, stop, clock=lambda: now)

    assert calls == ["fail", "succeed"]
    healthy, failing = Runs(manifest).recent()
    assert (healthy.schedule, healthy.status, healthy.summary) == (
        "healthy",
        "succeeded",
        "scheduled job succeeded",
    )
    assert (failing.schedule, failing.status, failing.summary) == (
        "failing",
        "failed",
        "scheduled job failed",
    )
    assert failing.log_pointer == "digest.err.log"
    with closing(connect(manifest.name)) as db:
        assert db.execute(
            "SELECT name, last_run_at, status FROM schedule_runs ORDER BY name"
        ).fetchall() == [
            ("failing", first.isoformat(), "error"),
            ("healthy", second.isoformat(), "ok"),
        ]


@pytest.mark.parametrize("retention", [1, 4])
def test_scheduler_reconciles_interrupted_runs_on_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retention: int
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    before = datetime(2024, 1, 1, tzinfo=UTC)
    restart = before + timedelta(minutes=1)
    manifest = Manifest(
        "digest",
        "/digest",
        8123,
        tmp_path,
        schedule=(
            Schedule("running-job", "0 * * * *", "unused:callback"),
            Schedule("queued-job", "0 * * * *", "unused:callback"),
        ),
        run_retention=retention,
    )
    runs = Runs(manifest, clock=lambda: before)
    running = runs.queue("schedule", schedule="running-job")
    runs.transition(running, "running")
    runs.artifact_dir(running).mkdir(parents=True)
    manual = runs.queue("manual")
    webhook = runs.queue("webhook")
    runs.transition(webhook, "running")
    queued = runs.queue("schedule", schedule="queued-job")

    stop = Event()
    stop.set()
    run_scheduler(manifest, stop, clock=lambda: restart)

    assert [(r.id, r.status, r.summary, r.finished_at) for r in runs.recent()] == [
        (run_id, "failed", "interrupted: process exited", restart.isoformat())
        for run_id in [queued, webhook, manual, running][:retention]
    ]
    assert runs.artifact_dir(running).is_dir() == (retention == 4)
    with closing(connect(manifest.name)) as db:
        assert db.execute(
            "SELECT name, last_run_at, status FROM schedule_runs ORDER BY name"
        ).fetchall() == [
            ("queued-job", before.isoformat(), "error"),
            ("running-job", before.isoformat(), "error"),
        ]
