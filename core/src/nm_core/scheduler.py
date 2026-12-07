"""Run manifest schedules in one process per service."""

import fcntl
import inspect
import logging
from asyncio import to_thread
from collections.abc import AsyncIterator, Callable
from concurrent.futures import Future
from contextlib import ExitStack, asynccontextmanager
from datetime import UTC, datetime
from importlib import import_module
from threading import Event, Thread

from ._validation import service_slug
from .config import data_dir
from .cron import parse_cron
from .errors import SafeError
from .manifest import Manifest
from .runs import Runs

_LOG = logging.getLogger(__name__)
_REASON_LIMIT = 200
_RETRY_SECONDS = 60


def _resolve(target: str):
    module, name = target.split(":")
    callback = getattr(import_module(module), name)
    if not callable(callback) or inspect.iscoroutinefunction(callback):
        raise ValueError(f"schedule target {target!r} must be a synchronous callable")
    inspect.signature(callback).bind()
    return callback


def _reason(exc: Exception) -> str:
    # Only SafeError messages are free of secrets; anything else may leak them.
    message = " ".join(str(exc).split()) if isinstance(exc, SafeError) else ""
    return message[:_REASON_LIMIT] or type(exc).__name__


def _start_scheduler(
    manifest: Manifest, stop: Event, clock: Callable[[], datetime], stack: ExitStack
):
    directory = data_dir() / service_slug(manifest.name)
    directory.mkdir(parents=True, exist_ok=True)
    lock = stack.enter_context((directory / "scheduler.lock").open("a"))
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        _LOG.info("scheduler for %s already has an owner", manifest.name)
        return None

    runs = Runs(manifest, clock=clock)
    runs.reconcile_interrupted()
    jobs = []
    if not stop.is_set():
        jobs = [
            (job.name, parse_cron(job.cron), _resolve(job.target))
            for job in manifest.schedule
        ]
    # Computed here so a bad zone fails startup; None later marks a recompute.
    deadlines: list[datetime | None] = [
        cron.next_run(clock()).astimezone(UTC) for _, cron, _ in jobs
    ]
    return runs, jobs, deadlines


def run_scheduler(
    manifest: Manifest,
    stop: Event,
    *,
    ready: Future[None] | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Block until stop is set; a service may call this on a dedicated thread.

    Run synchronous jobs serially at local cron times, with no replay on restart
    or catch-up after a job overruns. Only the lock owner runs jobs and
    reconciles receipts. Other workers signal readiness and return. Setting
    stop interrupts the wait but lets any running callback finish. Callback
    and bookkeeping exceptions log an error and do not stop the loop; after a
    bookkeeping error the loop waits a minute; a job whose callback has not
    started retries, and one whose callback ran resumes at its next cron time.
    Each job writes a receipt.
    The owner signals ready after reconciliation and job initialization, then
    returns immediately if there are no jobs. Startup errors are set on the
    ready future if supplied, or raised directly.
    The clock returns the current time as an aware UTC datetime.
    """
    with ExitStack() as stack:
        try:
            startup = _start_scheduler(manifest, stop, clock, stack)
        except BaseException as exc:
            if ready is None:
                raise
            ready.set_exception(exc)
            return
        if ready is not None:
            ready.set_result(None)
        if startup is None:
            return
        runs, jobs, deadlines = startup
        while jobs and not stop.is_set():
            try:
                _tick(manifest, runs, jobs, deadlines, stop, clock)
            except Exception as exc:  # noqa: BLE001 - a dead thread would stop all jobs
                _LOG.error("scheduler for %s failed: %s", manifest.name, _reason(exc))
                stop.wait(_RETRY_SECONDS)


def _tick(manifest, runs, jobs, deadlines, stop, clock) -> None:
    for index, (_, cron, _) in enumerate(jobs):
        if deadlines[index] is None:
            deadlines[index] = cron.next_run(clock()).astimezone(UTC)
    index = min(range(len(jobs)), key=deadlines.__getitem__)
    now = clock()
    if deadlines[index] > now:
        # Check at least once a minute in case the system clock changes.
        stop.wait(min(_RETRY_SECONDS, (deadlines[index] - now).total_seconds()))
        return

    name, cron, callback = jobs[index]
    run_id = runs.queue(
        "schedule", schedule=name, log_pointer=f"{manifest.name}.err.log"
    )
    runs.transition(run_id, "running")
    # Consume the occurrence only now: an earlier error retries it, a later
    # error never reruns it.
    deadlines[index] = None
    try:
        result = callback()
        if inspect.isawaitable(result):
            if inspect.iscoroutine(result):
                result.close()
            raise TypeError("schedule target returned an awaitable")
    except Exception as exc:  # noqa: BLE001 - isolate service callbacks
        reason = _reason(exc)
        _LOG.error("scheduled job %s failed: %s", name, reason)
        runs.transition(run_id, "failed", summary=f"scheduled job failed: {reason}")
    else:
        runs.transition(run_id, "succeeded", summary="scheduled job succeeded")
    deadlines[index] = cron.next_run(clock()).astimezone(UTC)


@asynccontextmanager
async def scheduled(manifest: Manifest) -> AsyncIterator[None]:
    """Run the manifest's schedule on a daemon thread while the body runs.

    Enter waits up to 10 seconds for scheduler startup and raises its error or
    the timeout. Exit stops the loop and waits for any running job to finish.
    """
    stop = Event()
    ready: Future[None] = Future()
    scheduler = Thread(
        target=run_scheduler,
        args=(manifest, stop),
        kwargs={"ready": ready},
        daemon=True,
    )
    scheduler.start()
    try:
        await to_thread(ready.result, timeout=10)
    except BaseException:
        # Startup timed out or failed; do not wait for a stuck scheduler.
        stop.set()
        raise
    try:
        yield
    finally:
        stop.set()
        await to_thread(scheduler.join)
