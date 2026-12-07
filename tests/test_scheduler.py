import multiprocessing
import sqlite3
import sys
import threading
from concurrent.futures import Future
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from types import ModuleType

import pytest
from nm_core.backup import create_backup
from nm_core.db import connect
from nm_core.github import GitHubError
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
        "scheduled job failed: RuntimeError",
    )
    assert failing.log_pointer == "digest.err.log"
    with closing(connect(manifest.name)) as db:
        assert list(
            map(
                tuple,
                db.execute(
                    "SELECT name, last_run_at, status FROM schedule_runs ORDER BY name"
                ),
            )
        ) == [
            ("failing", first.isoformat(), "error"),
            ("healthy", second.isoformat(), "ok"),
        ]


def test_scheduler_records_only_safe_failure_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_TZ", "UTC")
    monkeypatch.delenv("NM_BACKUP_DIR", raising=False)
    stop = Event()
    now = datetime(2024, 1, 1, tzinfo=UTC)
    secret = "token ghp_synthetic123 https://user:pass@example.test"

    def advance(seconds: float) -> bool:
        nonlocal now
        now += timedelta(seconds=seconds)
        return False

    def rate_limited():
        raise GitHubError("rate_limit", "GitHub rate limit reached", status=403)

    def backup():
        create_backup([])

    def leaky():
        stop.set()
        raise RuntimeError(f"{secret}\nAuthorization: Bearer {secret}")

    jobs = ModuleType("scheduler_reason_jobs")
    jobs.rate_limited, jobs.backup, jobs.leaky = rate_limited, backup, leaky
    monkeypatch.setitem(sys.modules, jobs.__name__, jobs)
    monkeypatch.setattr(stop, "wait", advance)
    manifest = Manifest(
        "digest",
        "/digest",
        8123,
        tmp_path,
        schedule=(
            Schedule("github", "1 * * * *", f"{jobs.__name__}:rate_limited"),
            Schedule("nightly", "2 * * * *", f"{jobs.__name__}:backup"),
            Schedule("leaky", "3 * * * *", f"{jobs.__name__}:leaky"),
        ),
    )

    run_scheduler(manifest, stop, clock=lambda: now)

    summaries = {run.schedule: run.summary for run in Runs(manifest).recent()}
    assert summaries == {
        "github": "scheduled job failed: GitHub rate limit reached (HTTP 403)",
        "nightly": "scheduled job failed: set NM_BACKUP_DIR to an existing "
        "directory on the backup SSD",
        "leaky": "scheduled job failed: RuntimeError",
    }
    assert "scheduled job github failed: GitHub rate limit reached" in caplog.text
    assert "ghp_synthetic123" not in caplog.text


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
        assert list(
            map(
                tuple,
                db.execute(
                    "SELECT name, last_run_at, status FROM schedule_runs ORDER BY name"
                ),
            )
        ) == [
            ("queued-job", before.isoformat(), "error"),
            ("running-job", before.isoformat(), "error"),
        ]


def _run_worker(manifest, trace, waiting=None, release=None):
    stop = Event()
    ready = Future()
    now = datetime(2024, 1, 1, tzinfo=UTC)
    reconcile = Runs.reconcile_interrupted

    with trace.open("w") as log, pytest.MonkeyPatch.context() as patch:

        def record_reconciliation(runs):
            log.write("reconcile\n")
            reconcile(runs)

        def advance(seconds):
            nonlocal now
            assert ready.done()
            if waiting is not None and not waiting.is_set():
                waiting.set()
                assert release.wait(10), "owner was not released"
            now += timedelta(seconds=seconds)
            return False

        def tick():
            log.write(f"tick {now.minute}\n")
            if now.minute == 2:
                stop.set()

        jobs = ModuleType("scheduler_test_jobs")
        jobs.tick = tick
        patch.setitem(sys.modules, jobs.__name__, jobs)
        patch.setattr(Runs, "reconcile_interrupted", record_reconciliation)
        patch.setattr(stop, "wait", advance)
        run_scheduler(manifest, stop, ready=ready, clock=lambda: now)
        ready.result(timeout=0)


def test_scheduler_has_one_cross_process_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_TZ", "UTC")
    manifest = Manifest(
        "digest",
        "/digest",
        8123,
        tmp_path,
        schedule=(Schedule("tick", "* * * * *", "scheduler_test_jobs:tick"),),
    )
    spawn = multiprocessing.get_context("spawn")
    waiting, release = spawn.Event(), spawn.Event()
    owner_trace, contender_trace = tmp_path / "owner", tmp_path / "contender"
    owner = spawn.Process(
        target=_run_worker, args=(manifest, owner_trace, waiting, release)
    )
    contender = spawn.Process(target=_run_worker, args=(manifest, contender_trace))

    owner.start()
    try:
        # Hold the owner between startup and the first tick while the contender runs.
        assert waiting.wait(5), "owner did not reach its first wait"
        contender.start()
        contender.join(5)
        assert contender.exitcode == 0
        release.set()
        owner.join(5)
        assert owner.exitcode == 0
    finally:
        release.set()
        for worker in (owner, contender):
            if worker.pid is not None:
                if worker.is_alive():
                    worker.kill()
                worker.join()
                worker.close()

    assert {
        "owner": owner_trace.read_text().splitlines(),
        "contender": contender_trace.read_text().splitlines(),
    } == {"owner": ["reconcile", "tick 1", "tick 2"], "contender": []}


def test_scheduler_survives_bookkeeping_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_TZ", "UTC")
    stop = Event()
    now = datetime(2024, 1, 1, tzinfo=UTC)
    waits, calls, failed = [], [], set()
    queue, transition = Runs.queue, Runs.transition

    def advance(seconds: float) -> bool:
        nonlocal now
        waits.append(seconds)
        if len(waits) > 10:
            stop.set()
        now += timedelta(seconds=seconds)
        return stop.is_set()

    def locked_once(runs, *args, **kwargs):
        # Before the callback: the occurrence must retry after the backoff.
        if "queue" not in failed:
            failed.add("queue")
            raise sqlite3.OperationalError("database is locked")
        return queue(runs, *args, **kwargs)

    def finish_locked_once(runs, run_id, status, **kwargs):
        # After the callback: the occurrence must not run again.
        if status == "succeeded" and "finish" not in failed:
            failed.add("finish")
            raise sqlite3.OperationalError("database is locked")
        return transition(runs, run_id, status, **kwargs)

    def tick():
        calls.append(now)
        if len(calls) == 2:
            stop.set()

    jobs = ModuleType("scheduler_locked_jobs")
    jobs.tick = tick
    monkeypatch.setitem(sys.modules, jobs.__name__, jobs)
    monkeypatch.setattr(Runs, "queue", locked_once)
    monkeypatch.setattr(Runs, "transition", finish_locked_once)
    monkeypatch.setattr(stop, "wait", advance)
    manifest = Manifest(
        "digest",
        "/digest",
        8123,
        tmp_path,
        schedule=(Schedule("tick", "* * * * *", f"{jobs.__name__}:tick"),),
    )
    errors = []
    monkeypatch.setattr(threading, "excepthook", errors.append)
    thread = threading.Thread(
        target=run_scheduler, args=(manifest, stop), kwargs={"clock": lambda: now}
    )
    thread.start()
    thread.join(10)

    minute = timedelta(minutes=1)
    start = datetime(2024, 1, 1, tzinfo=UTC)
    # 00:01 queue fails, retried at 00:02; 00:02 receipt fails after the
    # callback, so the next run is 00:04, not a rerun at 00:03.
    assert calls == [start + 2 * minute, start + 4 * minute]
    assert waits == [60, 60, 60, 60]
    assert not errors and not thread.is_alive()
    assert "scheduler for digest failed: OperationalError" in caplog.text
    assert "database is locked" not in caplog.text
    assert sorted(run.status for run in Runs(manifest).recent()) == [
        "running",
        "succeeded",
    ]


def test_scheduler_bad_zone_fails_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_TZ", "Not/AZone")
    jobs = ModuleType("scheduler_zone_jobs")
    jobs.tick = lambda: None
    monkeypatch.setitem(sys.modules, jobs.__name__, jobs)
    manifest = Manifest(
        "digest",
        "/digest",
        8123,
        tmp_path,
        schedule=(Schedule("tick", "0 3 * * *", f"{jobs.__name__}:tick"),),
    )
    stop, ready = Event(), Future()
    thread = threading.Thread(
        target=run_scheduler, args=(manifest, stop), kwargs={"ready": ready}
    )
    thread.start()
    try:
        with pytest.raises(ValueError, match="NM_TZ must name an IANA time zone"):
            ready.result(timeout=10)
    finally:
        stop.set()
        thread.join(10)
    assert not thread.is_alive()
