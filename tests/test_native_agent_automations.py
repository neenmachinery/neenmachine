import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from nm_core.cron import parse_cron
from nm_core.db import connect, transaction
from nm_svc_agent import automations, personal_manager, watchers

DAILY = parse_cron("0 8 * * *")
WEEKLY_REVIEW = parse_cron("0 9 * * 1")


class Ingest:
    """The activity ingest's dedupe: insert-or-ignore on (source, external_id)."""

    def __init__(self):
        self.events = {}

    def __call__(self, event):
        key = (event["source"], event["external_id"])
        created = key not in self.events
        self.events.setdefault(key, event)
        return created


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setenv("NM_TZ", "America/Toronto")
    watchers.initialize()
    automations.initialize()
    personal_manager.initialize()


def local(text):
    return datetime.fromisoformat(text + "-05:00")


def test_double_fire_of_one_slot_is_one_event(store):
    ingest = Ingest()
    assert automations.emit_brief(
        local("2026-12-20T08:00:00.4"), cron=DAILY, ingest=ingest
    )
    # A second fire of the same slot, later in the day or after a restart.
    assert not automations.emit_brief(
        local("2026-12-20T08:00:59"), cron=DAILY, ingest=ingest
    )
    assert not automations.catch_up_brief(
        local("2026-12-20T09:30"), cron=DAILY, ingest=ingest
    )
    [event] = ingest.events.values()
    assert event["external_id"] == "morning-brief:2026-12-20T08:00-05:00"
    assert event["source"] == "schedule" and event["kind"] == "morning-brief"
    automations.emit_brief(local("2026-12-21T08:00:01"), cron=DAILY, ingest=ingest)
    assert len(ingest.events) == 2


@pytest.mark.parametrize(
    ("now", "emitted"),
    [
        ("2026-12-20T07:59", None),  # today's slot is not due yet
        ("2026-12-20T08:00", "2026-12-20T08:00-05:00"),
        ("2026-12-20T11:59", "2026-12-20T08:00-05:00"),
        ("2026-12-20T12:00", None),  # too late to catch up
        ("2026-12-20T23:00", None),
    ],
)
def test_startup_catch_up_only_for_todays_slot_before_noon(store, now, emitted):
    ingest = Ingest()
    assert automations.catch_up_brief(local(now), cron=DAILY, ingest=ingest) is bool(
        emitted
    )
    assert [e["extra"]["slot"] for e in ingest.events.values()] == (
        [emitted] if emitted else []
    )


def test_catch_up_retries_while_activity_is_down(store, monkeypatch):
    calls = []

    def catch_up(now):
        calls.append(now)
        if len(calls) < 3:
            raise OSError("connection refused")
        return True

    monkeypatch.setattr(automations, "catch_up_brief", catch_up)
    stop = asyncio.Event()
    asyncio.run(asyncio.wait_for(automations.catch_up(stop, wait=0), 10))
    assert len(calls) == 3


def account(percent, resets="2026-12-20T13:00:00+00:00", kind="five_hour"):
    window = {
        "kind": kind,
        "used_percent": percent,
        "window_minutes": 300 if kind == "five_hour" else 10080,
        "resets_at": resets,
    }
    return {"id": "anthropic:work", "usage": {"snapshot": {"windows": [window]}}}


NOW = datetime(2026, 12, 20, 10, tzinfo=UTC)


def test_account_low_fires_once_per_threshold_per_window(store):
    ingest = Ingest()

    def check(percent, resets="2026-12-20T13:00:00+00:00"):
        return automations.check_accounts(
            [account(percent, resets)], NOW, ingest=ingest
        )

    assert check(79.9) == []
    [first] = check(80)
    assert first.endswith(":80")
    assert check(94.9) == []
    # The reset time drifts a little between readings: still the same window.
    assert check(90, "2026-12-20T13:00:07+00:00") == []
    [second] = check(95, "2026-12-20T13:00:07+00:00")
    assert second == first[: -len("80")] + "95"
    assert check(100) == []
    # The next window alerts again; a jump straight to 95 sends only 95.
    [third] = check(96, "2026-12-20T18:00:00+00:00")
    assert third.endswith("2026-12-20T18:00:00+00:00:95")
    assert check(85, "2026-12-20T18:00:00+00:00") == []
    events = list(ingest.events.values())
    assert [e["extra"]["threshold"] for e in events] == [80, 95, 95]
    for event in events:
        assert event["source"] == "agent" and event["kind"] == "account_low"
        assert event["extra"]["account"] == "anthropic:work"
        for key in event["extra"]:
            for word in ("token", "secret", "pwd", "credential", "password"):
                assert word not in key


def test_account_low_failed_ingest_is_retried(store):
    def down(_event):
        raise OSError("activity is down")

    with pytest.raises(OSError):
        automations.check_accounts([account(81)], NOW, ingest=down)
    ingest = Ingest()
    assert len(automations.check_accounts([account(81)], NOW, ingest=ingest)) == 1


def test_account_windows_are_independent(store):
    ingest = Ingest()
    week = account(85, "2026-12-24T00:00:00+00:00", "seven_day")
    sent = automations.check_accounts([account(85), week], NOW, ingest=ingest)
    assert len(sent) == 2


def test_account_window_already_reset_does_not_alert(store):
    # A stale usage reading (the engine idle past the reset) is not current use.
    ingest = Ingest()
    stale = account(96, (NOW - timedelta(minutes=1)).isoformat())
    assert automations.check_accounts([stale], NOW, ingest=ingest) == []
    assert ingest.events == {}


def builtin_names():
    return {w["name"]: w for w in watchers.list_watchers()}


def test_builtins_created_once_and_never_overwritten(store):
    created = automations.install_builtins()
    assert created == [spec["name"] for spec in automations.BUILTINS]
    found = builtin_names()
    assert all(w["created_by"] == "operator" for w in found.values())
    brief = found["morning-brief"]
    edited = watchers.update(
        brief["id"],
        brief["version"],
        {"name": "morning-brief", "filter": {"source": "schedule", "kinds": []}},
    )
    assert automations.install_builtins() == []
    assert watchers.get(brief["id"]) == edited


def test_deleted_builtin_is_not_recreated(store):
    automations.install_builtins()
    alerts = builtin_names()["failure-alerts"]
    watchers.delete(alerts["id"], alerts["version"])
    assert automations.install_builtins() == []
    assert "failure-alerts" not in builtin_names()


def test_builtin_keeps_an_existing_watcher_of_the_same_name(store):
    mine = watchers.create(
        {"name": "failure-alerts-ci", "filter": {"source": "github"}},
        created_by="agent",
    )
    created = automations.install_builtins()
    assert "failure-alerts-ci" not in created
    assert watchers.get(mine["id"]) == mine
    with closing(connect("agent")) as db, transaction(db):
        row = db.execute(
            "SELECT watcher_id FROM builtin_watchers WHERE name='failure-alerts-ci'"
        ).fetchone()
    assert row["watcher_id"] == mine["id"]


@pytest.mark.parametrize(
    ("event", "hit"),
    [
        ({"source": "neenmachine", "kind": "service_down"}, "failure-alerts"),
        ({"source": "neenmachine", "kind": "service_up"}, "failure-alerts"),
        (
            {
                "source": "neenmachine",
                "kind": "doctor_failed",
                "extra": {"failed_checks": "backup"},
            },
            None,
        ),
        (
            {
                "source": "neenmachine",
                "kind": "doctor_failed",
                "extra": {"failed_checks": "backup, launchd"},
            },
            "failure-alerts",
        ),
        ({"source": "neenmachine", "kind": "backup_stale"}, "failure-alerts"),
        ({"source": "neenmachine", "kind": "doctor_ok"}, "failure-alerts"),
        ({"source": "neenmachine", "kind": "backup_ok"}, "failure-alerts"),
        ({"source": "github", "kind": "ci_failed"}, "failure-alerts-ci"),
        ({"source": "github", "kind": "ci_fixed"}, "failure-alerts-ci"),
        ({"source": "agent", "kind": "account_low"}, "failure-alerts-accounts"),
        ({"source": "agent", "kind": "personal_reminder"}, "personal-reminders"),
        ({"source": "schedule", "kind": "morning-brief"}, "morning-brief"),
        (
            {"source": "schedule", "kind": "improvement-review"},
            "improvement-review",
        ),
        ({"source": "agent", "kind": "improvement_batch_ready"}, None),
        ({"source": "agent", "kind": "improvement_applied"}, None),
        ({"source": "agent", "kind": "improvement_failed"}, None),
        ({"source": "agent", "kind": "improvement_rolled_back"}, None),
        ({"source": "documents", "kind": "expiry_due"}, "documents-reminders"),
        ({"source": "documents", "kind": "document_failed"}, "documents-reminders"),
        ({"source": "documents", "kind": "tax_packet_due"}, "documents-reminders"),
        ({"source": "documents", "kind": "other_kind"}, None),
        ({"source": "agent", "kind": "expiry_due"}, None),
    ],
)
def test_builtin_filters(event, hit):
    found = [
        spec["name"]
        for spec in automations.BUILTINS
        if watchers.matches(watchers.Filter.model_validate(spec["filter"]), event)
    ]
    assert found == ([hit] if hit else [])


# The failure alerts as the first release created them.
ALERTS_V1 = {
    "source": "neenmachine",
    "kinds": ["service_down", "run_failed", "doctor_failed", "backup_stale"],
    "exclude": {"extra.failed_checks": "^backup$"},
}
CI_V1 = {"source": "github", "kinds": ["ci_failed"]}


def first_release_install(**filters):
    for name, filter in filters.items():
        watcher = watchers.create(
            {"name": name, "filter": filter}, created_by="operator"
        )
        with closing(connect("agent")) as db, transaction(db, write=True):
            db.execute(
                "INSERT INTO builtin_watchers VALUES (?,?,?)",
                (name, watcher["id"], watchers.now()),
            )


def test_unedited_failure_alerts_get_the_open_key_and_recoveries(store):
    first_release_install(**{"failure-alerts": ALERTS_V1, "failure-alerts-ci": CI_V1})
    automations.install_builtins()
    found = builtin_names()
    alerts = found["failure-alerts"]
    assert "service_up" in alerts["filter"]["kinds"], "the built-in was not updated"
    assert alerts["open_key"]["key"] == ["scope"] and alerts["version"] == 2
    assert found["failure-alerts-ci"]["filter"]["kinds"] == ["ci_failed", "ci_fixed"]
    # Once current, a later start changes nothing.
    automations.install_builtins()
    assert builtin_names() == found


def test_edited_failure_alerts_are_never_overwritten(store):
    edited = dict(ALERTS_V1, kinds=["service_down"])
    first_release_install(**{"failure-alerts": edited, "failure-alerts-ci": CI_V1})
    alerts = builtin_names()["failure-alerts"]
    ci = builtin_names()["failure-alerts-ci"]
    # Pausing is not an edit: a paused built-in is updated and stays paused.
    paused = watchers.pause(ci["id"], ci["version"])
    automations.install_builtins()
    assert watchers.get(alerts["id"]) == alerts
    upgraded = watchers.get(ci["id"])
    assert upgraded["open_key"] is not None and upgraded["enabled"] is False
    assert upgraded["version"] == paused["version"] + 1


def test_documents_reminders_builtin_is_filter_only_and_preserves_edits_and_deletions(
    store,
):
    created = automations.install_builtins()
    assert "documents-reminders" in created
    docs_watcher = builtin_names()["documents-reminders"]
    assert docs_watcher["created_by"] == "operator"
    assert docs_watcher["enabled"] is True
    assert docs_watcher["filter"] == {
        "source": "documents",
        "kinds": ["expiry_due", "document_failed", "tax_packet_due"],
        "match": {},
        "exclude": {},
    }
    assert docs_watcher["judge"] is None
    assert docs_watcher["open_key"] is None

    # Operator edit is preserved across restarts/re-installs.
    edited = watchers.update(
        docs_watcher["id"],
        docs_watcher["version"],
        {
            "name": "documents-reminders",
            "filter": {"source": "documents", "kinds": ["expiry_due"]},
        },
    )
    assert automations.install_builtins() == []
    assert watchers.get(docs_watcher["id"]) == edited

    # Operator deletion is respected: deleted built-in is never recreated.
    watchers.delete(edited["id"], edited["version"])
    assert automations.install_builtins() == []
    assert "documents-reminders" not in builtin_names()


def test_documents_reminders_builtin_preserves_preexisting_same_name_watcher(store):
    existing = watchers.create(
        {
            "name": "documents-reminders",
            "filter": {"source": "documents", "kinds": ["document_failed"]},
        },
        created_by="operator",
    )
    created = automations.install_builtins()
    assert "documents-reminders" not in created
    assert watchers.get(existing["id"]) == existing


def test_weekly_improvement_review_schedule_is_idempotent_per_local_week(store):
    ingest = Ingest()
    # Monday 2026-12-21 09:00 local -> 2026-W52.
    assert automations.emit_improvement_review(
        local("2026-12-21T09:00:00.4"), cron=WEEKLY_REVIEW, ingest=ingest
    )
    # Duplicate fires within the same week and Monday catch-up dedupe to one event.
    assert not automations.emit_improvement_review(
        local("2026-12-21T09:00:59"), cron=WEEKLY_REVIEW, ingest=ingest
    )
    assert not automations.emit_improvement_review(
        local("2026-12-22T10:00:00"), cron=WEEKLY_REVIEW, ingest=ingest
    )
    assert not automations.catch_up_improvement_review(
        local("2026-12-21T10:30:00"), cron=WEEKLY_REVIEW, ingest=ingest
    )
    [event] = ingest.events.values()
    assert event["source"] == "schedule"
    assert event["kind"] == "improvement-review"
    assert event["external_id"] == "improvement-review:2026-W52"
    assert event["extra"] == {
        "slot": "2026-W52",
        "scheduled_at": "2026-12-21T09:00-05:00",
        "trigger_kind": "scheduled",
    }

    # Next Monday 2026-12-28 09:00 local -> 2026-W53.
    assert automations.emit_improvement_review(
        local("2026-12-28T09:00:01"), cron=WEEKLY_REVIEW, ingest=ingest
    )
    assert len(ingest.events) == 2
    assert ("schedule", "improvement-review:2026-W53") in ingest.events


def test_weekly_improvement_review_respects_nm_tz_override(store, monkeypatch):
    # 2026-12-21T00:05:00Z is Monday 09:05 in Asia/Tokyo (+09:00),
    # but Sunday 19:05 in America/Toronto (-05:00).
    instant = datetime(2026, 12, 21, 0, 5, tzinfo=UTC)

    monkeypatch.setenv("NM_TZ", "Asia/Tokyo")
    tokyo_ingest = Ingest()
    assert automations.emit_improvement_review(
        instant, cron=WEEKLY_REVIEW, ingest=tokyo_ingest
    )
    [tokyo_event] = tokyo_ingest.events.values()
    assert tokyo_event["external_id"] == "improvement-review:2026-W52"
    assert tokyo_event["extra"]["scheduled_at"] == "2026-12-21T09:00+09:00"

    monkeypatch.setenv("NM_TZ", "America/Toronto")
    toronto_ingest = Ingest()
    assert automations.emit_improvement_review(
        instant, cron=WEEKLY_REVIEW, ingest=toronto_ingest
    )
    [toronto_event] = toronto_ingest.events.values()
    assert toronto_event["external_id"] == "improvement-review:2026-W51"
    assert toronto_event["extra"]["scheduled_at"] == "2026-12-14T09:00-05:00"


@pytest.mark.parametrize(
    ("now", "emitted"),
    [
        ("2026-12-21T08:59", None),  # Monday before 09:00
        ("2026-12-21T09:00", "2026-W52"),
        ("2026-12-21T11:59", "2026-W52"),
        ("2026-12-21T12:00", None),  # past catch-up window
        ("2026-12-22T09:30", None),  # Tuesday is not Monday's catch-up day
    ],
)
def test_improvement_review_catch_up_only_monday_morning(store, now, emitted):
    ingest = Ingest()
    assert automations.catch_up_improvement_review(
        local(now), cron=WEEKLY_REVIEW, ingest=ingest
    ) is bool(emitted)
    assert [e["extra"]["slot"] for e in ingest.events.values()] == (
        [emitted] if emitted else []
    )


def test_improvement_review_builtin_watcher_is_filter_only(store):
    automations.install_builtins()
    watcher = builtin_names()["improvement-review"]
    assert watcher["created_by"] == "operator"
    assert watcher["filter"] == {
        "source": "schedule",
        "kinds": ["improvement-review"],
        "match": {},
        "exclude": {},
    }
    assert watcher["judge"] is None
    assert watcher["open_key"] is None
