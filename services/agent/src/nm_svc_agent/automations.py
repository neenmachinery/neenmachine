"""Agent automations: the morning-brief schedule, daily personal-reminders
schedule, weekly self-improvement review schedule, account usage alerts, and
the built-in watchers that hand them (and failure events) to the main thread.

Producers only append activity events over loopback (`POST
/activity/api/events`); the activity stream's `UNIQUE(source, external_id)` is
the dedupe. Built-in watchers turn the events into main-thread host events.
Nothing here texts: the agent decides in the main thread.
"""

import asyncio
import logging
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from nm_core.cron import parse_cron, schedule_zone
from nm_core.db import connect, transaction
from nm_core.errors import SafeError
from nm_core.manifest import discover, load_manifest
from nm_core.web import REPO_ROOT

from . import personal_manager, watchers
from .upstream import request

_LOG = logging.getLogger("nm_core.agent.automations")

BRIEF = "morning-brief"
IMPROVEMENT_REVIEW = "improvement-review"
PERSONAL_REMINDERS = "personal-reminders"
PERSONAL_REMINDER_KIND = "personal_reminder"
# A missed brief or weekly review is emitted at startup only before this local hour.
CATCH_UP_BEFORE = 12
# Highest first: one usage reading emits only the highest threshold it reached.
THRESHOLDS = (95, 80)
# Kept long enough to cover the longest usage window (seven days).
_ALERT_KEEP = timedelta(days=30)

# Built-in watchers, owned by the operator once created. Doctor's `backup`
# check repeats `backup_stale`, so a doctor failure whose only failing check is
# `backup` is excluded.
#
# The failure alerts carry an open key rule (`watchers.OpenKey`), the key being
# the source, the kind, and the service (`scope`: the service name, `dashboard`
# for doctor and backups, the repo for CI) plus the CI workflow. A failure is
# delivered unless its key is open (delivered, and no recovery since); a
# recovery (service_up, doctor_ok, backup_ok, ci_fixed) is delivered only when
# its key is open. So the last alert about a service matches its state.
#
# `replaces` is the filter an earlier release created the built-in with: an
# existing built-in still at it (unedited) moves to the current definition.
_ALERTS_V1 = {
    "source": "neenmachine",
    "kinds": ["service_down", "run_failed", "doctor_failed", "backup_stale"],
    "exclude": {"extra.failed_checks": "^backup$"},
}
_CI_V1 = {"source": "github", "kinds": ["ci_failed"]}
BUILTINS = (
    {"name": BRIEF, "filter": {"source": "schedule", "kinds": [BRIEF]}},
    {
        "name": "failure-alerts",
        "filter": _ALERTS_V1
        | {"kinds": [*_ALERTS_V1["kinds"], "service_up", "doctor_ok", "backup_ok"]},
        "open_key": {
            "key": ["scope"],
            "recover": {
                "service_up": "service_down",
                "doctor_ok": "doctor_failed",
                "backup_ok": "backup_stale",
            },
        },
        "replaces": _ALERTS_V1,
    },
    {
        "name": "failure-alerts-ci",
        "filter": {"source": "github", "kinds": ["ci_failed", "ci_fixed"]},
        "open_key": {
            "key": ["scope", "extra.workflow"],
            "recover": {"ci_fixed": "ci_failed"},
        },
        "replaces": _CI_V1,
    },
    {
        "name": "failure-alerts-accounts",
        "filter": {"source": "agent", "kinds": ["account_low"]},
    },
    {
        "name": IMPROVEMENT_REVIEW,
        "filter": {"source": "schedule", "kinds": [IMPROVEMENT_REVIEW]},
    },
    {
        "name": PERSONAL_REMINDERS,
        "filter": {"source": "agent", "kinds": [PERSONAL_REMINDER_KIND]},
    },
    {
        "name": "documents-reminders",
        "filter": {
            "source": "documents",
            "kinds": ["expiry_due", "document_failed", "tax_packet_due"],
        },
    },
)

_SCHEMA = (
    # A built-in name once created; a watcher deleted later is not created again.
    """CREATE TABLE IF NOT EXISTS builtin_watchers (
        name TEXT PRIMARY KEY, watcher_id INTEGER NOT NULL, created_at TEXT NOT NULL
    )""",
    # The usage window an account alert was sent for. `resets_at` is the
    # window's first seen reset time, its stable key across small drifts.
    """CREATE TABLE IF NOT EXISTS account_alerts (
        account TEXT NOT NULL, window TEXT NOT NULL, resets_at TEXT NOT NULL,
        threshold INTEGER NOT NULL, PRIMARY KEY (account, window, resets_at, threshold)
    )""",
)


def initialize():
    with closing(connect("agent")) as db, transaction(db, write=True):
        for statement in _SCHEMA:
            db.execute(statement)


def _manifests():
    return {m.name: m for m in discover(REPO_ROOT)}


def _ingest_event(event) -> tuple[int, bool]:
    """Append one activity event; return `(event_id, created)`."""
    activity = _manifests().get("activity")
    if activity is None:
        raise SafeError("no activity service")
    status, body = request(activity, "POST", "/events", event)
    if (
        not 200 <= status < 300
        or type(body.get("id")) is not int
        or not isinstance(body.get("created"), bool)
    ):
        raise SafeError(f"activity ingest answered HTTP {status}")
    return body["id"], body["created"]


def _ingest(event) -> bool:
    """Append one activity event; True when it is new, False for a duplicate."""
    return _ingest_event(event)[1]


def emit_activity_event(event) -> int | None:
    """Best-effort metadata-only activity ingest; returns event id or None."""
    try:
        event_id, _created = _ingest_event(event)
        return event_id
    except Exception as exc:  # noqa: BLE001 - best-effort activity trace
        _LOG.warning("activity event emit skipped: %s", type(exc).__name__)
        return None


# Morning brief and weekly self-improvement review.


def _job_cron(name: str):
    manifest = load_manifest(Path(__file__).resolve().parents[2] / "service.toml")
    return parse_cron(next(job.cron for job in manifest.schedule if job.name == name))


def _brief_cron():
    return _job_cron(BRIEF)


def _improvement_review_cron():
    return _job_cron(IMPROVEMENT_REVIEW)


def _personal_reminders_cron():
    return _job_cron(PERSONAL_REMINDERS)


def last_slot(cron, now: datetime, *, lookback_days: int = 1) -> datetime | None:
    """The latest due time at or before `now` within `lookback_days`, local."""
    zone = schedule_zone()
    slot = cron.next_run(now - timedelta(days=lookback_days), tz=zone)
    if slot > now:
        return None
    while (later := cron.next_run(slot, tz=zone)) <= now:
        slot = later
    return slot


def brief_event(slot: datetime) -> dict:
    at = slot.isoformat(timespec="minutes")
    return {
        "source": "schedule",
        "kind": BRIEF,
        "title": "morning brief due",
        "occurred_at": slot.isoformat(),
        "external_id": f"{BRIEF}:{at}",
        "extra": {"slot": at},
    }


def emit_brief(now: datetime, *, cron=None, ingest=_ingest) -> bool:
    slot = last_slot(cron or _brief_cron(), now)
    if slot is None:
        raise SafeError("morning brief ran outside its schedule")
    return ingest(brief_event(slot))


def morning_brief():
    """Schedule target: append the brief event of the slot that is due."""
    emit_brief(datetime.now(UTC))


def catch_up_brief(now: datetime, *, cron=None, ingest=_ingest) -> bool:
    """Emit today's brief slot when it passed and it is before CATCH_UP_BEFORE
    local. The slot's dedupe key makes this a no-op when the brief already ran.
    Returns True when a missed brief was emitted."""
    slot = last_slot(cron or _brief_cron(), now)
    local = now.astimezone(schedule_zone())
    if slot is None or slot.date() != local.date() or local.hour >= CATCH_UP_BEFORE:
        return False
    return ingest(brief_event(slot))


def weekly_slot_id(slot: datetime) -> str:
    """Stable local ISO-week slot id (`YYYY-Www`) respecting NM_TZ / host zone."""
    local = slot.astimezone(schedule_zone())
    iso = local.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def improvement_review_event(slot: datetime) -> dict:
    """Metadata-only `schedule/improvement-review` event for one local-week slot."""
    local = slot.astimezone(schedule_zone())
    week_slot = weekly_slot_id(local)
    at = local.isoformat(timespec="minutes")
    return {
        "source": "schedule",
        "kind": IMPROVEMENT_REVIEW,
        "title": f"weekly improvement review due ({week_slot})",
        "occurred_at": local.isoformat(),
        "external_id": f"{IMPROVEMENT_REVIEW}:{week_slot}",
        "extra": {
            "slot": week_slot,
            "scheduled_at": at,
            "trigger_kind": "scheduled",
        },
    }


def emit_improvement_review(now: datetime, *, cron=None, ingest=_ingest) -> bool:
    """Append the weekly Monday 09:00 local improvement-review event once per week."""
    slot = last_slot(cron or _improvement_review_cron(), now, lookback_days=8)
    if slot is None:
        raise SafeError("improvement review ran outside its schedule")
    return ingest(improvement_review_event(slot))


def improvement_review():
    """Schedule target: append the weekly improvement-review event due now."""
    emit_improvement_review(datetime.now(UTC))


def catch_up_improvement_review(now: datetime, *, cron=None, ingest=_ingest) -> bool:
    """Emit Monday's weekly review slot if Monday 09:00 passed before CATCH_UP_BEFORE
    local. The slot's dedupe key makes this a no-op when it already ran."""
    slot = last_slot(cron or _improvement_review_cron(), now, lookback_days=8)
    local = now.astimezone(schedule_zone())
    if slot is None or slot.date() != local.date() or local.hour >= CATCH_UP_BEFORE:
        return False
    return ingest(improvement_review_event(slot))


# Personal reminders (NM-267 S3).


def personal_reminder_event(
    signal: personal_manager.ReminderSignal, slot: datetime
) -> dict:
    """Generic, PII-free `agent/personal_reminder` activity event for one stage."""
    local = slot.astimezone(schedule_zone())
    return {
        "source": "agent",
        "kind": PERSONAL_REMINDER_KIND,
        "title": "personal reminder due",
        "occurred_at": local.isoformat(),
        "external_id": signal.external_id,
        "extra": signal.activity_extra(),
    }


def _emit_personal_reminders_slot(
    slot: datetime,
    *,
    ingest=_ingest,
    leap_day_policy: str = "march_1",
) -> list[str]:
    """Prune expired terminal commitments and emit due personal reminder signals
    for `slot`, returning newly created external_ids. Writes no local reminder
    marker so an activity outage fails cleanly and a later rerun retries the
    exact same fixed external_ids."""
    pruned = personal_manager.prune_commitments(slot)
    if pruned:
        _LOG.info("personal commitments pruned: count=%d", pruned)
    signals = personal_manager.due(slot, leap_day_policy=leap_day_policy)
    created: list[str] = []
    for signal in signals:
        event = personal_reminder_event(signal, slot)
        try:
            if ingest(event):
                created.append(signal.external_id)
        except Exception as exc:
            _LOG.warning(
                "personal reminder ingest failed: error=%s due=%d created=%d",
                type(exc).__name__,
                len(signals),
                len(created),
            )
            raise
    if created:
        _LOG.info(
            "personal reminders emitted: due=%d created=%d",
            len(signals),
            len(created),
        )
    return created


def emit_personal_reminders(
    now: datetime,
    *,
    cron=None,
    ingest=_ingest,
    leap_day_policy: str = "march_1",
) -> list[str]:
    """Emit due personal reminders for the latest 08:00 local schedule slot."""
    slot = last_slot(cron or _personal_reminders_cron(), now)
    if slot is None:
        raise SafeError("personal reminders ran outside its schedule")
    return _emit_personal_reminders_slot(
        slot, ingest=ingest, leap_day_policy=leap_day_policy
    )


def personal_reminders():
    """Schedule target: emit due personal reminders for today's 08:00 local slot."""
    emit_personal_reminders(datetime.now(UTC))


def catch_up_personal_reminders(
    now: datetime,
    *,
    cron=None,
    ingest=_ingest,
    leap_day_policy: str = "march_1",
) -> list[str]:
    """Same-day startup catch-up for today's 08:00 local personal-reminders slot.

    Runs once today's 08:00 local slot has passed on the same local calendar
    date (no quiet-hours cutoff). Produces identical external_ids and slot
    timestamps to the scheduled run so activity dedupe makes reruns safe.
    """
    slot = last_slot(cron or _personal_reminders_cron(), now)
    local = now.astimezone(schedule_zone())
    if slot is None or slot.date() != local.date():
        return []
    return _emit_personal_reminders_slot(
        slot, ingest=ingest, leap_day_policy=leap_day_policy
    )


# Account usage.


def _level(percent) -> int | None:
    return next((t for t in THRESHOLDS if percent >= t), None)


def check_accounts(accounts, now: datetime, *, ingest=_ingest) -> list[str]:
    """Append `agent`/`account_low` for each usage window that reached a
    threshold it has not alerted in this window. Returns the external ids
    sent. A failed append records nothing, so the next check retries it."""
    sent = []
    with closing(connect("agent")) as db:
        with transaction(db, write=True):
            cutoff = (now - _ALERT_KEEP).isoformat()
            db.execute("DELETE FROM account_alerts WHERE resets_at < ?", (cutoff,))
        for account in accounts:
            name = account["id"]
            snapshot = account["usage"].get("snapshot") or {}
            for window in snapshot.get("windows", []):
                level = _level(window["used_percent"])
                # A window already reset is a stale reading, not current use.
                if level is None or datetime.fromisoformat(window["resets_at"]) <= now:
                    continue
                key = _window_key(db, name, window, level)
                if key is None:
                    continue
                event = _account_event(name, window, key, level)
                ingest(event)
                with transaction(db, write=True):
                    db.execute(
                        "INSERT OR IGNORE INTO account_alerts VALUES (?,?,?,?)",
                        (name, window["kind"], key, level),
                    )
                sent.append(event["external_id"])
    return sent


def _window_key(db, account, window, level) -> str | None:
    """The window's stable key, or None when it already alerted at `level` or
    above. A reading whose reset time is within half a window of a recorded
    one is the same window."""
    resets = datetime.fromisoformat(window["resets_at"])
    half = timedelta(minutes=window["window_minutes"] / 2)
    with transaction(db):
        rows = db.execute(
            "SELECT resets_at, threshold FROM account_alerts WHERE account=? AND window=?",
            (account, window["kind"]),
        ).fetchall()
    same = [
        row
        for row in rows
        if abs(datetime.fromisoformat(row["resets_at"]) - resets) < half
    ]
    if any(row["threshold"] >= level for row in same):
        return None
    return same[0]["resets_at"] if same else window["resets_at"]


def _account_event(account, window, key, level) -> dict:
    percent = window["used_percent"]
    return {
        "source": "agent",
        "kind": "account_low",
        "title": f"account {account} used {percent:g}% of its {window['kind']} window",
        "occurred_at": datetime.now(UTC).isoformat(),
        "external_id": f"account_low:{account}:{window['kind']}:{key}:{level}",
        "extra": {
            "account": account,
            "window": window["kind"],
            "used_percent": percent,
            "threshold": level,
            "resets_at": window["resets_at"],
        },
    }


def account_usage():
    """Schedule target: alert on account usage. An unreachable engine or
    activity service is logged, not a failed run: a failed run is itself an
    alert, and this job runs every few minutes."""
    try:
        status, body = request(_manifests()["agent"], "GET", "/accounts")
        if status != 200:
            _LOG.info("account usage check skipped: accounts answered HTTP %s", status)
            return
        check_accounts(body["accounts"], datetime.now(UTC))
    except Exception as exc:  # noqa: BLE001 - a failed run would be an alert itself
        _LOG.warning("account usage check skipped: %s", type(exc).__name__)


# Built-in watchers.


def _definition(spec) -> dict:
    return {"name": spec["name"], "filter": spec["filter"]}


def install_builtins() -> list[str]:
    """Create each built-in watcher once, owned by the operator. An existing
    watcher of the same name is kept as it is; a built-in the operator deleted
    is not created again. A built-in still at the definition it `replaces`
    moves to the current one. Returns the names created."""
    with closing(connect("agent")) as db, transaction(db):
        done = {
            row["name"]: row["watcher_id"]
            for row in db.execute("SELECT name, watcher_id FROM builtin_watchers")
        }
    created = []
    for spec in BUILTINS:
        if spec["name"] in done:
            _upgrade(spec, done[spec["name"]])
            continue
        watcher_id, new = _builtin_id(spec)
        if watcher_id is None:
            continue
        if new:
            created.append(spec["name"])
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute(
                "INSERT OR IGNORE INTO builtin_watchers VALUES (?,?,?)",
                (spec["name"], watcher_id, watchers.now()),
            )
    return created


def _builtin_id(spec) -> tuple[int | None, bool]:
    """(the watcher id, whether it is new): created now, or the existing
    watcher of the same name; None when it cannot be created."""
    try:
        watcher = watchers.create(
            _definition(spec), created_by="operator", open_key=spec.get("open_key")
        )
        return watcher["id"], True
    except watchers.WatcherError as exc:
        if exc.code != "name_taken":
            _LOG.warning("built-in watcher %s not created: %s", spec["name"], exc)
            return None, False
    watcher_id = next(
        w["id"] for w in watchers.list_watchers() if w["name"] == spec["name"]
    )
    _upgrade(spec, watcher_id)
    return watcher_id, False


def _upgrade(spec, watcher_id) -> None:
    """Move a built-in still at the definition it `replaces` (name, filter, no
    judge, no open key rule) to the current one. Anything else is an operator
    edit, a deleted watcher, or already current: kept as it is."""
    if "replaces" not in spec:
        return
    try:
        watcher = watchers.get(watcher_id)
    except watchers.WatcherError:
        return  # deleted
    old = watchers.Filter.model_validate(spec["replaces"]).model_dump()
    if (watcher["name"], watcher["filter"], watcher["judge"], watcher["open_key"]) != (
        spec["name"],
        old,
        None,
        None,
    ):
        return
    try:
        watchers.update(
            watcher_id,
            watcher["version"],
            _definition(spec),
            open_key=spec["open_key"],
        )
    except watchers.WatcherError as exc:  # changed meanwhile: keep it
        _LOG.warning("built-in watcher %s not updated: %s", spec["name"], exc)


async def _catch_up_once(label: str, fn, now: datetime) -> bool:
    try:
        emitted = await asyncio.to_thread(fn, now)
        if emitted:
            count = len(emitted) if isinstance(emitted, list) else 1
            _LOG.info("emitted %d missed %s", count, label)
        return True
    except Exception as exc:  # noqa: BLE001 - retry; never end the task silently
        _LOG.warning("%s catch-up failed: %s", label, type(exc).__name__)
        return False


async def catch_up(stop, *, attempts=5, wait=30.0):
    """Startup: emit missed morning-brief, weekly improvement-review, or
    same-day personal-reminders slots, retrying while activity starts."""
    pending = [
        ("morning brief", lambda now: catch_up_brief(now)),
        ("improvement review", lambda now: catch_up_improvement_review(now)),
        ("personal reminders", lambda now: catch_up_personal_reminders(now)),
    ]
    for _ in range(attempts):
        now = datetime.now(UTC)
        still_pending = []
        for label, fn in pending:
            if not await _catch_up_once(label, fn, now):
                still_pending.append((label, fn))
        pending = still_pending
        if not pending:
            return
        try:
            await asyncio.wait_for(stop.wait(), wait)
            return
        except TimeoutError:
            pass
