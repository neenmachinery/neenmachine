"""Run manifest schedules inside a single service process."""

import inspect
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from importlib import import_module
from threading import Event

from .cron import parse_cron
from .manifest import Manifest
from .runs import Runs

_LOG = logging.getLogger(__name__)


def _resolve(target: str):
    module, name = target.split(":")
    callback = getattr(import_module(module), name)
    if not callable(callback) or inspect.iscoroutinefunction(callback):
        raise ValueError(f"schedule target {target!r} must be a synchronous callable")
    inspect.signature(callback).bind()
    return callback


def run_scheduler(
    manifest: Manifest,
    stop: Event,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Block until stop is set; a service may call this on a dedicated thread.

    Run synchronous jobs serially at local cron times, with no replay on restart
    or catch-up after a job overruns. Use only one runner per service. Setting
    stop interrupts the wait but lets any running callback finish. Startup
    errors propagate; callback exceptions log an error and do not stop the loop.
    Reconcile interrupted receipts before scheduling any jobs. Each job writes
    a run receipt. With no schedules, return after reconciliation.
    The clock returns the current time as an aware UTC datetime.
    """
    runs = Runs(manifest, clock=clock)
    runs.reconcile_interrupted()
    if not manifest.schedule or stop.is_set():
        return
    jobs = [
        (job.name, parse_cron(job.cron), _resolve(job.target))
        for job in manifest.schedule
    ]
    now = clock()
    deadlines = [cron.next_run(now).astimezone(UTC) for _, cron, _ in jobs]
    while not stop.is_set():
        index = min(range(len(jobs)), key=deadlines.__getitem__)
        now = clock()
        if deadlines[index] > now:
            # Check at least once a minute in case the system clock changes.
            stop.wait(min(60, (deadlines[index] - now).total_seconds()))
            continue

        name, cron, callback = jobs[index]
        run_id = runs.queue(
            "schedule", schedule=name, log_pointer=f"{manifest.name}.err.log"
        )
        runs.transition(run_id, "running")
        try:
            result = callback()
            if inspect.isawaitable(result):
                if inspect.iscoroutine(result):
                    result.close()
                raise TypeError("schedule target returned an awaitable")
        except Exception as exc:  # noqa: BLE001 - isolate service callbacks
            _LOG.error("scheduled job %s failed (%s)", name, type(exc).__name__)
            runs.transition(run_id, "failed", summary="scheduled job failed")
        else:
            runs.transition(run_id, "succeeded", summary="scheduled job succeeded")
        deadlines[index] = cron.next_run(clock()).astimezone(UTC)
