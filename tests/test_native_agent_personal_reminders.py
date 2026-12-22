"""NM-267 S3: deterministic personal reminders through schedule, activity, and watcher.

Verifies deterministic due stages, schedule/catch-up dedupe, privacy, admission,
host-event delivery without direct phone sends, and provisioned signal fields.
Live model compliance with the reminder prompt is probabilistic and not tested here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import closing
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from nm_core.cron import parse_cron
from nm_core.db import connect
from nm_core.manifest import load_manifest
from nm_core.scheduler import _resolve
from nm_core.web import REPO_ROOT
from nm_svc_activity import store as activity_store
from nm_svc_activity.app import app as activity_app
from nm_svc_agent import automations, main_thread, provision, watchers
from nm_svc_agent import personal_manager as pm
from nm_svc_agent.main_service import MainThreadService
from nm_svc_agent.main_thread import MainThread, ReplayTurn
from nm_svc_agent.watch_runner import Activity, Runner, host_events
from test_native_agent_imessage import Clock, setup, within
from test_native_agent_main_thread import bind_fixture, rows
from test_native_agent_media import drain
from test_native_agent_watchers import all_hits, no_judge

DAILY = parse_cron("0 8 * * *")

SENTINEL_NAME = "SYNTH-REMINDER-PERSON-4821"
SENTINEL_ALIAS = "SYNTH-REMINDER-ALIAS-7394"
SENTINEL_SUMMARY = "SYNTH-REMINDER-PROMISE-6105"


def local(text: str, offset: str = "-05:00") -> datetime:
    return datetime.fromisoformat(f"{text}{offset}")


class _MemoryIngest:
    """In-memory stand-in for activity's UNIQUE(source, external_id) ingest."""

    def __init__(self):
        self.events: dict[tuple[str, str], dict] = {}
        self.calls: list[dict] = []

    def __call__(self, event: dict) -> bool:
        self.calls.append(event)
        key = (event["source"], event["external_id"])
        created = key not in self.events
        self.events.setdefault(key, event)
        return created


class _ActivityClientAdapter(Activity):
    """Bridge `watch_runner.Activity` to the real `nm_svc_activity` FastAPI app."""

    def __init__(self, client: TestClient):
        self._client = client

    async def _get(self, query: str) -> list[dict]:
        resp = self._client.get(f"/activity/api/events?{query}")
        assert resp.status_code == 200, resp.text
        return resp.json()["events"]


def _real_activity_ingest(client: TestClient):
    def ingest(event: dict) -> bool:
        resp = client.post("/activity/api/events", json=event)
        assert resp.status_code == 200, resp.text
        return resp.json()["created"]

    return ingest


def _due_for(stamp: str, record_id: str) -> list[pm.ReminderSignal]:
    return [s for s in pm.due(local(stamp)) if s.record_id == record_id]


def _find_sensitive_leaks(
    surface: str,
    *,
    exact: tuple[str, ...] = (),
    tokens: tuple[str, ...] = (),
) -> list[str]:
    leaks = [value for value in exact if value in surface]
    leaks.extend(
        token
        for token in tokens
        if re.search(rf"(?<![0-9A-Za-z]){re.escape(token)}(?![0-9A-Za-z])", surface)
    )
    return leaks


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("NM_TZ", "America/Toronto")
    watchers.initialize()
    automations.initialize()
    pm.initialize()
    activity_store.initialize()


def _create_person(name: str = SENTINEL_NAME, **fields) -> dict:
    return pm.change(
        {"op": "person.create", "display_name": name, **fields},
        now=local("2026-12-01T09:00"),
    )


# --- 1. Exact deterministic stage tests ---------------------------------------


def test_dated_commitment_stages_boundaries_and_lifecycle(env):
    person = _create_person()
    # Due 2026-12-20 12:00 local (17:00 UTC), created 19 days earlier.
    cmt = pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "operator_to_person",
            "summary": SENTINEL_SUMMARY,
            "due_at": "2026-12-20T12:00:00-05:00",
        },
        now=local("2026-12-01T09:00"),
    )

    expected_by_day = [
        ("2026-12-12T08:00", None),
        ("2026-12-13T08:00", "commitment_due_7d"),
        ("2026-12-14T08:00", "commitment_due_7d"),
        ("2026-12-18T08:00", "commitment_due_7d"),
        ("2026-12-19T08:00", "commitment_due_1d"),
        ("2026-12-20T08:00", "commitment_due_day"),
        ("2026-12-22T08:00", "commitment_due_day"),
        ("2026-12-23T08:00", "commitment_overdue_3d"),
        ("2026-12-30T08:00", "commitment_overdue_3d"),
    ]
    seen_ids: dict[str, str] = {}
    for stamp, expected_stage in expected_by_day:
        signals = pm.due(local(stamp))
        if expected_stage is None:
            assert signals == [], stamp
            continue
        assert len(signals) == 1, (stamp, signals)
        sig = signals[0]
        assert sig.record_type == "commitment"
        assert sig.record_id == cmt["id"]
        assert sig.record_version == 1
        assert sig.stage == expected_stage
        assert sig.occurrence is None
        assert sig.activity_extra() == {
            "record_type": "commitment",
            "record_id": cmt["id"],
            "record_version": 1,
            "stage": expected_stage,
        }
        if expected_stage in seen_ids:
            assert sig.external_id == seen_ids[expected_stage]
        else:
            seen_ids[expected_stage] = sig.external_id
    assert len(set(seen_ids.values())) == 4

    # Editing due_at bumps version and shifts stages out of window cleanly.
    moved = pm.change(
        {
            "op": "commitment.update",
            "id": cmt["id"],
            "due_at": "2027-01-10T12:00:00-05:00",
        },
        expected_version=1,
        now=local("2026-12-20T10:00"),
    )
    assert moved["version"] == 2
    assert pm.due(local("2026-12-20T08:00")) == []
    [v2_sig] = pm.due(local("2027-01-03T08:00"))
    assert v2_sig.record_version == 2
    assert v2_sig.stage == "commitment_due_7d"
    assert v2_sig.external_id != seen_ids["commitment_due_7d"]

    # Completed and canceled commitments produce no signals.
    pm.change(
        {"op": "commitment.complete", "id": cmt["id"]},
        expected_version=2,
        now=local("2027-01-03T09:00"),
    )
    assert pm.due(local("2027-01-10T08:00")) == []

    other = pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "person_to_operator",
            "summary": "Send invoice",
            "due_at": "2026-12-20T12:00:00-05:00",
        },
        now=local("2026-12-01T09:00"),
    )
    assert [s.stage for s in pm.due(local("2026-12-20T08:00"))] == [
        "commitment_due_day"
    ]
    pm.change(
        {"op": "commitment.update", "id": other["id"], "status": "canceled"},
        expected_version=1,
        now=local("2026-12-19T12:00"),
    )
    assert pm.due(local("2026-12-20T08:00")) == []


def test_dated_commitment_respects_nm_tz_local_date(env, monkeypatch):
    person = _create_person()
    # 2026-12-20T02:00:00Z is Dec 19 21:00 in America/Toronto, Dec 20 02:00 in UTC.
    pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "operator_to_person",
            "summary": "Timezone test",
            "due_at": "2026-12-20T02:00:00Z",
        },
        now=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
    )
    instant = datetime(2026, 12, 19, 13, 0, tzinfo=UTC)  # Dec 19 08:00 Toronto

    monkeypatch.setenv("NM_TZ", "America/Toronto")
    assert [s.stage for s in pm.due(instant)] == ["commitment_due_day"]

    monkeypatch.setenv("NM_TZ", "UTC")
    assert [s.stage for s in pm.due(instant)] == ["commitment_due_1d"]


@pytest.mark.parametrize(
    ("created_at", "check_on", "expected_stage", "earlier_check"),
    [
        # Created 5 days before due (Dec 15 for Dec 20): due_7d is nearest current stage.
        ("2026-12-15T10:00", "2026-12-15T08:00", "commitment_due_7d", None),
        # Created 1 day before due: due_7d skipped; only due_1d is eligible.
        (
            "2026-12-19T10:00",
            "2026-12-19T08:00",
            "commitment_due_1d",
            "2026-12-13T08:00",
        ),
        # Created on due day: due_7d and due_1d skipped; only due_day is eligible.
        (
            "2026-12-20T10:00",
            "2026-12-20T08:00",
            "commitment_due_day",
            "2026-12-19T08:00",
        ),
        # Created 1 day overdue: due_7d/due_1d skipped; due_day is nearest current stage.
        (
            "2026-12-21T10:00",
            "2026-12-21T08:00",
            "commitment_due_day",
            "2026-12-19T08:00",
        ),
        # Created 5 days overdue: earlier stages skipped; overdue_3d is nearest current stage.
        (
            "2026-12-25T10:00",
            "2026-12-25T08:00",
            "commitment_overdue_3d",
            "2026-12-20T08:00",
        ),
    ],
)
def test_creation_past_stages_skip_earlier_and_keep_nearest_current(
    env, created_at, check_on, expected_stage, earlier_check
):
    person = _create_person()
    pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "operator_to_person",
            "summary": "Past-at-creation promise",
            "due_at": "2026-12-20T12:00:00-05:00",
        },
        now=local(created_at),
    )
    if earlier_check is not None:
        assert pm.due(local(earlier_check)) == []
    signals = pm.due(local(check_on))
    assert [s.stage for s in signals] == [expected_stage]


def test_undated_commitment_review_on_and_snooze_versioning(env):
    person = _create_person()
    # Created Dec 1 without due_at -> default review_on is Dec 8.
    cmt = pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "person_to_operator",
            "summary": "Send final notes",
        },
        now=local("2026-12-01T11:00"),
    )
    assert cmt["due_at"] is None and cmt["review_on"] == "2026-12-08"

    assert pm.due(local("2026-12-07T08:00")) == []
    [day7] = pm.due(local("2026-12-08T08:00"))
    [day8] = pm.due(local("2026-12-09T08:00"))
    assert day7.stage == "commitment_review"
    assert day7.record_version == 1
    assert day7.external_id == day8.external_id

    # Snooze by 5 days from Dec 8 -> review_on becomes Dec 13, version becomes 2.
    snoozed = pm.change(
        {"op": "commitment.update", "id": cmt["id"], "snooze_days": 5},
        expected_version=1,
        now=local("2026-12-08T09:00"),
    )
    assert snoozed["review_on"] == "2026-12-13" and snoozed["version"] == 2
    assert pm.due(local("2026-12-12T08:00")) == []
    [v2] = pm.due(local("2026-12-13T08:00"))
    assert v2.stage == "commitment_review"
    assert v2.record_version == 2
    assert v2.external_id != day7.external_id


def test_birthday_stages_year_boundary_and_annual_dedupe(env):
    april = _create_person(
        "April Person", birthday_month=4, birthday_day=12, birthday_year=1989
    )
    jan = _create_person("January Person", birthday_month=1, birthday_day=5)

    for stamp, expected in (
        ("2026-03-28T08:00", []),
        ("2026-03-29T08:00", [(april["id"], "birthday_14d", 2026)]),
        ("2026-04-09T08:00", [(april["id"], "birthday_14d", 2026)]),
        ("2026-04-10T08:00", [(april["id"], "birthday_2d", 2026)]),
        ("2026-04-11T08:00", [(april["id"], "birthday_2d", 2026)]),
        ("2026-04-12T08:00", [(april["id"], "birthday_day", 2026)]),
        ("2026-04-13T08:00", []),
    ):
        got = [(s.record_id, s.stage, s.occurrence) for s in pm.due(local(stamp))]
        assert got == expected, stamp

    # Same unedited person (v1) gets a distinct external_id in 2027 without leaking birth year.
    [sig_2026] = pm.due(local("2026-04-12T08:00"))
    [sig_2027] = pm.due(local("2027-04-12T08:00"))
    assert sig_2026.record_version == sig_2027.record_version == 1
    assert sig_2026.external_id != sig_2027.external_id
    for sig in (sig_2026, sig_2027):
        assert "1989" not in sig.external_id
        assert "04-12" not in sig.external_id
        assert set(sig.activity_extra()) == {
            "record_type",
            "record_id",
            "record_version",
            "stage",
        }

    # Year-boundary birthday (Jan 5) reminded 14 days early in late December for next year.
    assert pm.due(local("2026-12-21T08:00")) == []
    [dec22] = pm.due(local("2026-12-22T08:00"))
    [jan03] = pm.due(local("2027-01-03T08:00"))
    [jan05] = pm.due(local("2027-01-05T08:00"))
    assert pm.due(local("2027-01-06T08:00")) == []
    assert (dec22.record_id, dec22.stage, dec22.occurrence) == (
        jan["id"],
        "birthday_14d",
        2027,
    )
    assert (jan03.record_id, jan03.stage, jan03.occurrence) == (
        jan["id"],
        "birthday_2d",
        2027,
    )
    assert (jan05.record_id, jan05.stage, jan05.occurrence) == (
        jan["id"],
        "birthday_day",
        2027,
    )


def test_february_29_leap_day_policy_defaults_to_march_1(env):
    leap = _create_person("Leap Person", birthday_month=2, birthday_day=29)

    # Non-leap year 2026: default policy maps Feb 29 -> March 1.
    for stamp, expected_stage in (
        ("2026-02-14T08:00", None),
        ("2026-02-15T08:00", "birthday_14d"),
        ("2026-02-27T08:00", "birthday_2d"),
        ("2026-02-28T08:00", "birthday_2d"),
        ("2026-03-01T08:00", "birthday_day"),
        ("2026-03-02T08:00", None),
    ):
        got = [s.stage for s in pm.due(local(stamp))]
        assert got == ([expected_stage] if expected_stage else []), stamp

    # Leap year 2028: actual Feb 29.
    for stamp, expected_stage in (
        ("2028-02-14T08:00", None),
        ("2028-02-15T08:00", "birthday_14d"),
        ("2028-02-27T08:00", "birthday_2d"),
        ("2028-02-28T08:00", "birthday_2d"),
        ("2028-02-29T08:00", "birthday_day"),
        ("2028-03-01T08:00", None),
    ):
        got = [s.stage for s in pm.due(local(stamp))]
        assert got == ([expected_stage] if expected_stage else []), stamp

    # Explicit opt-in february_28 policy in non-leap year 2026.
    assert [
        s.stage
        for s in pm.due(local("2026-02-14T08:00"), leap_day_policy="february_28")
    ] == ["birthday_14d"]
    assert [
        s.stage
        for s in pm.due(local("2026-02-26T08:00"), leap_day_policy="february_28")
    ] == ["birthday_2d"]
    [feb28] = pm.due(local("2026-02-28T08:00"), leap_day_policy="february_28")
    assert (feb28.record_id, feb28.stage, feb28.occurrence) == (
        leap["id"],
        "birthday_day",
        2026,
    )
    assert pm.due(local("2026-03-01T08:00"), leap_day_policy="february_28") == []

    with pytest.raises(pm.PersonalManagerError) as err:
        pm.due(datetime(2026, 3, 1, 8, 0))
    assert err.value.code == "invalid_date"
    with pytest.raises(pm.PersonalManagerError) as err:
        pm.due(local("2026-03-01T08:00"), leap_day_policy="invalid")
    assert err.value.code == "invalid_params"


def test_opt_in_contact_cadence_stages_and_opt_out(env):
    # No cadence set -> never reminded even with old last_contact_at.
    _create_person("No Cadence", last_contact_at="2020-01-01T12:00:00Z")
    # Cadence set without last_contact_at -> never fabricates a contact date.
    _create_person("No Contact Yet", contact_interval_days=30)
    # 42-day cadence from Nov 1 -> 7d warning Dec 6, lapse Dec 13.
    cadence = _create_person(
        "Cadence Person",
        last_contact_at="2026-11-01T12:00:00-05:00",
        contact_interval_days=42,
    )
    # Minimum 7-day cadence from Dec 1 -> no day-0 warning, lapses Dec 8.
    weekly = _create_person(
        "Weekly Person",
        last_contact_at="2026-12-01T12:00:00-05:00",
        contact_interval_days=7,
    )

    for stamp, expected in (
        ("2026-12-05T08:00", []),
        ("2026-12-06T08:00", [(cadence["id"], "contact_7d")]),
        (
            "2026-12-08T08:00",
            sorted([(cadence["id"], "contact_7d"), (weekly["id"], "contact_lapsed")]),
        ),
        (
            "2026-12-13T08:00",
            sorted(
                [(cadence["id"], "contact_lapsed"), (weekly["id"], "contact_lapsed")]
            ),
        ),
    ):
        got = [(s.record_id, s.stage) for s in pm.due(local(stamp))]
        assert got == expected, stamp

    # Recording a new contact bumps version and resets the cadence window.
    [old_lapsed] = _due_for("2026-12-13T08:00", cadence["id"])
    pm.change(
        {
            "op": "person.update",
            "id": cadence["id"],
            "last_contact_at": "2026-12-13T10:00:00-05:00",
        },
        expected_version=1,
        now=local("2026-12-13T10:00"),
    )
    assert _due_for("2027-01-16T08:00", cadence["id"]) == []
    [v2_warn] = _due_for("2027-01-17T08:00", cadence["id"])
    [v2_lapse] = _due_for("2027-01-24T08:00", cadence["id"])
    assert (v2_warn.stage, v2_warn.record_version) == ("contact_7d", 2)
    assert (v2_lapse.stage, v2_lapse.record_version) == ("contact_lapsed", 2)
    assert v2_lapse.external_id != old_lapsed.external_id


def test_person_can_emit_birthday_and_cadence_together_and_due_never_prunes_retention(
    env,
):
    person = _create_person(
        "Both Person",
        birthday_month=12,
        birthday_day=20,
        last_contact_at="2026-11-20T12:00:00-05:00",
        contact_interval_days=30,
    )
    # Retention cleanup is S5: old completed/canceled commitments stay untouched.
    old_cmt = pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "operator_to_person",
            "summary": "Old finished task",
        },
        now=local("2025-01-01T10:00"),
    )
    pm.change(
        {"op": "commitment.complete", "id": old_cmt["id"]},
        expected_version=1,
        now=local("2025-01-02T10:00"),
    )

    signals = pm.due(local("2026-12-20T08:00"))
    assert [(s.record_id, s.stage) for s in signals] == [
        (person["id"], "birthday_day"),
        (person["id"], "contact_lapsed"),
    ]
    assert pm.query({"op": "commitment.get", "id": old_cmt["id"]})["status"] == (
        "completed"
    )


# --- 2. Schedule manifest, same-day catch-up, and outage retry ----------------


def test_schedule_and_same_day_catch_up_produce_identical_ids_with_no_quiet_hours(env):
    manifest = load_manifest(REPO_ROOT / "services/agent/service.toml")
    jobs = {job.name: job for job in manifest.schedule}
    assert "personal-reminders" in jobs
    assert jobs["personal-reminders"].cron == "0 8 * * *"
    assert jobs["personal-reminders"].target == (
        "nm_svc_agent.automations:personal_reminders"
    )
    assert _resolve(jobs["personal-reminders"].target) is automations.personal_reminders

    person = _create_person(birthday_month=12, birthday_day=20)
    pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "operator_to_person",
            "summary": SENTINEL_SUMMARY,
            "due_at": "2026-12-21T12:00:00-05:00",
        },
        now=local("2026-12-01T09:00"),
    )

    # Before 08:00 local: catch-up does not run early.
    early = _MemoryIngest()
    assert (
        automations.catch_up_personal_reminders(
            local("2026-12-20T07:59"), cron=DAILY, ingest=early
        )
        == []
    )
    assert early.calls == []

    # Scheduled 08:00 run vs same-day catch-up (morning and late evening: no quiet hours).
    sched_ingest = _MemoryIngest()
    morning_ingest = _MemoryIngest()
    evening_ingest = _MemoryIngest()

    sched_ids = automations.emit_personal_reminders(
        local("2026-12-20T08:00:00.4"), cron=DAILY, ingest=sched_ingest
    )
    morning_ids = automations.catch_up_personal_reminders(
        local("2026-12-20T09:30"), cron=DAILY, ingest=morning_ingest
    )
    evening_ids = automations.catch_up_personal_reminders(
        local("2026-12-20T22:45"), cron=DAILY, ingest=evening_ingest
    )
    assert len(sched_ids) == 2
    assert sched_ids == morning_ids == evening_ids
    assert sched_ingest.events == morning_ingest.events == evening_ingest.events

    # Re-running catch-up after schedule against the same ingest is a pure dedupe no-op.
    assert (
        automations.catch_up_personal_reminders(
            local("2026-12-20T15:00"), cron=DAILY, ingest=sched_ingest
        )
        == []
    )
    assert len(sched_ingest.events) == 2


def test_activity_outage_writes_no_marker_logs_safely_and_retries(
    env, monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    person = _create_person(
        SENTINEL_NAME,
        aliases=[SENTINEL_ALIAS],
        birthday_month=12,
        birthday_day=20,
        birthday_year=1988,
        last_contact_at="2026-11-01T12:00:00-05:00",
        contact_interval_days=30,
    )
    pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "operator_to_person",
            "summary": SENTINEL_SUMMARY,
            "due_at": "2026-12-20T12:00:00-05:00",
        },
        now=local("2026-12-01T09:00"),
    )

    # Snapshot tables before outage to confirm no reminder marker table or row is written.
    with closing(connect("agent")) as db:
        tables_before = {
            r[0]
            for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }

    # Partial outage: first event succeeds, second fails.
    real_ingest = _MemoryIngest()
    flaky_calls = 0

    def flaky(event: dict) -> bool:
        nonlocal flaky_calls
        flaky_calls += 1
        if flaky_calls == 2:
            raise OSError("connection refused")
        return real_ingest(event)

    with pytest.raises(OSError):
        automations.emit_personal_reminders(
            local("2026-12-20T08:00"), cron=DAILY, ingest=flaky
        )
    assert len(real_ingest.events) == 1

    # Rerun retries all signals with identical fixed external_ids: first dedupes, rest succeed.
    retried = automations.emit_personal_reminders(
        local("2026-12-20T08:05"), cron=DAILY, ingest=real_ingest
    )
    assert len(retried) == 2
    assert len(real_ingest.events) == 3

    with closing(connect("agent")) as db:
        tables_after = {
            r[0]
            for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert tables_after == tables_before

    # Startup catch_up task retries transient outage for personal reminders too.
    attempts = []

    def retry_reminders(now: datetime) -> list[str]:
        attempts.append(now)
        if len(attempts) < 3:
            raise OSError("activity starting")
        return ["personal_reminder:person:per_x:v1:y2026:birthday_day"]

    monkeypatch.setattr(automations, "catch_up_brief", lambda _now: False)
    monkeypatch.setattr(automations, "catch_up_improvement_review", lambda _now: False)
    monkeypatch.setattr(automations, "catch_up_personal_reminders", retry_reminders)
    stop = asyncio.Event()
    asyncio.run(asyncio.wait_for(automations.catch_up(stop, wait=0), 10))
    assert len(attempts) == 3

    # Logs carry fixed safe metadata and zero PII or dates.
    assert "personal reminder ingest failed: error=OSError" in caplog.text
    for forbidden in (
        SENTINEL_NAME,
        SENTINEL_ALIAS,
        SENTINEL_SUMMARY,
        "1988",
        "12-20",
        "11-01",
    ):
        assert forbidden not in caplog.text


# --- 3. Real activity, watcher, and main-thread public-contract tests ---------


def test_real_activity_and_watcher_dedupe_and_pii_safety(env, caplog):
    caplog.set_level(logging.DEBUG)
    person = _create_person(
        SENTINEL_NAME,
        aliases=[SENTINEL_ALIAS],
        birthday_month=12,
        birthday_day=20,
        birthday_year=1985,
        last_contact_at="2026-11-10T12:00:00-05:00",
        contact_interval_days=30,
    )
    cmt = pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "operator_to_person",
            "summary": SENTINEL_SUMMARY,
            "due_at": "2026-12-21T12:00:00-05:00",
        },
        now=local("2026-12-01T09:00"),
    )

    automations.install_builtins()
    watcher = next(
        w for w in watchers.list_watchers() if w["name"] == "personal-reminders"
    )
    assert watcher["created_by"] == "operator"
    assert watcher["filter"] == {
        "source": "agent",
        "kinds": ["personal_reminder"],
        "match": {},
        "exclude": {},
    }
    assert watcher["judge"] is None
    assert watcher["open_key"] is None

    async def check():
        main = await MainThread.open()
        await bind_fixture(main)
        service = await MainThreadService.open(main, "/nonexistent/zeta.sock")
        with closing(TestClient(activity_app)) as client:
            ingest = _real_activity_ingest(client)
            activity = _ActivityClientAdapter(client)
            runner = Runner(activity, host_events(service.enqueue_host_event), no_judge)
            assert await runner.poll() == 0

            # Run schedule + duplicate catch-up: activity creates each stage once.
            first = automations.emit_personal_reminders(
                local("2026-12-20T08:00"), cron=DAILY, ingest=ingest
            )
            second = automations.catch_up_personal_reminders(
                local("2026-12-20T10:00"), cron=DAILY, ingest=ingest
            )
            assert len(first) == 3 and second == []

            stored_events = client.get(
                "/activity/api/events", params={"after": 0, "limit": 50}
            ).json()["events"]
            assert len(stored_events) == 3
            for ev in stored_events:
                assert ev["source"] == "agent"
                assert ev["kind"] == "personal_reminder"
                assert ev["title"] == "personal reminder due"
                assert set(ev["extra"]) == {
                    "record_type",
                    "record_id",
                    "record_version",
                    "stage",
                }
                assert ev["extra"]["record_id"] in {person["id"], cmt["id"]}

            # Watcher delivers each stage once without ever invoking a judge.
            assert await runner.poll() == 3
            hits = all_hits()
            assert len(hits) == 3
            assert all(h["outcome"] == "delivered" for h in hits)
            assert all(h["watcher_id"] == watcher["id"] for h in hits)

            # Even if an activity row is deleted and re-ingested with a new id,
            # watch_hits UNIQUE(watcher_id, source, external_id) suppresses duplicates.
            reingest = stored_events[0]
            activity_store.delete_events("agent", [reingest["external_id"]])
            assert automations.emit_personal_reminders(
                local("2026-12-20T08:05"), cron=DAILY, ingest=ingest
            ) == [reingest["external_id"]]
            assert await runner.poll() == 1
            assert len(all_hits()) == 3
            assert (
                len(rows("SELECT id FROM main_thread_events WHERE channel='host'")) == 3
            )

            # Inspect every persisted surface + logs for any PII or sensitive date leak.
            surfaces = json.dumps(
                {
                    "watcher": watcher,
                    "activity": stored_events,
                    "hits": hits,
                    "host_events": rows(
                        "SELECT id, external_message_id, text, context "
                        "FROM main_thread_events WHERE channel='host'"
                    ),
                    "audit": rows(
                        "SELECT type, tool, summary, result FROM audit_events"
                    ),
                    "logs": caplog.text,
                }
            )
            assert (
                _find_sensitive_leaks(
                    surfaces,
                    exact=(SENTINEL_NAME, SENTINEL_ALIAS, SENTINEL_SUMMARY),
                    tokens=("1985", "12-21", "11-10"),
                )
                == []
            )

    asyncio.run(asyncio.wait_for(check(), 10))


def test_pii_surface_leak_check_matches_whole_tokens_without_id_flakes():
    exact = (SENTINEL_NAME, SENTINEL_ALIAS, SENTINEL_SUMMARY)
    tokens = ("1985", "12-21", "11-10")

    # Incidental UUID/ID/port alphanumeric sequences must not trigger false positives.
    uuid_with_1985 = json.dumps({"id": "d0e1985f-1234-4abc-8def-001122334455"})
    assert _find_sensitive_leaks(uuid_with_1985, exact=exact, tokens=tokens) == []

    clean_surface = json.dumps(
        {
            "watcher": {"id": "d0e1985f-1234-4abc-8def-001122334455"},
            "activity": [
                {
                    "external_id": (
                        "personal_reminder:person:"
                        "per_a1985f0e2c3b4d5e6f7a8b9c:v1:y2026:birthday_day"
                    ),
                    "extra": {"record_id": "cmt_00000012-2100-4abc-8def-abcdef11-1099"},
                }
            ],
            "logs": (
                "HTTP Request: GET http://127.0.0.1:51985/activity/api/events "
                "id=a12-21b ref=x11-10y"
            ),
        }
    )
    assert _find_sensitive_leaks(clean_surface, exact=exact, tokens=tokens) == []

    # Exact birth year and date tokens written to a surface are detected.
    assert _find_sensitive_leaks(
        json.dumps(
            {"id": "d0e1985f-1234-4abc-8def-001122334455", "birthday_year": 1985}
        ),
        exact=exact,
        tokens=tokens,
    ) == ["1985"]
    assert _find_sensitive_leaks(
        json.dumps({"birthday": "1985-12-20"}),
        exact=exact,
        tokens=tokens,
    ) == ["1985"]
    assert _find_sensitive_leaks(
        json.dumps({"due_date": "2026-12-21"}),
        exact=exact,
        tokens=tokens,
    ) == ["12-21"]
    assert _find_sensitive_leaks(
        json.dumps({"note": "due 12-21"}),
        exact=exact,
        tokens=tokens,
    ) == ["12-21"]
    assert _find_sensitive_leaks(
        json.dumps({"last_contact_date": "2026-11-10"}),
        exact=exact,
        tokens=tokens,
    ) == ["11-10"]
    assert _find_sensitive_leaks(
        json.dumps({"note": "last seen 11-10"}),
        exact=exact,
        tokens=tokens,
    ) == ["11-10"]

    # Boundary checks: alphanumeric neighbors on either side are not whole tokens.
    for non_token in (
        "a1985",
        "1985b",
        "51985",
        "a12-21",
        "12-21b",
        "112-21",
        "a11-10",
        "11-10b",
        "11-109",
    ):
        assert _find_sensitive_leaks(non_token, exact=exact, tokens=tokens) == [], (
            non_token
        )

    # Sentinel name, alias, and summary keep exact substring detection.
    for sentinel in exact:
        assert _find_sensitive_leaks(
            f"prefix{sentinel}suffix",
            exact=exact,
            tokens=tokens,
        ) == [sentinel]


def test_refused_admission_follows_existing_host_limit_and_next_stage_still_fires(
    env, monkeypatch
):
    person = _create_person()
    cmt1 = pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "operator_to_person",
            "summary": "First promise",
            "due_at": "2026-12-20T12:00:00-05:00",
        },
        now=local("2026-12-01T09:00"),
    )
    cmt2 = pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "operator_to_person",
            "summary": "Second promise",
            "due_at": "2026-12-20T12:00:00-05:00",
        },
        now=local("2026-12-01T09:00"),
    )
    automations.install_builtins()

    async def check():
        main = await MainThread.open()
        await bind_fixture(main)
        service = await MainThreadService.open(main, "/nonexistent/zeta.sock")
        with closing(TestClient(activity_app)) as client:
            ingest = _real_activity_ingest(client)
            runner = Runner(
                _ActivityClientAdapter(client),
                host_events(service.enqueue_host_event),
                no_judge,
            )
            await runner.poll()

            # Cap host daily admission at 1: second due_7d stage is refused_admission.
            monkeypatch.setattr(main_thread, "HOST_EVENT_LIMIT", 1)
            automations.emit_personal_reminders(
                local("2026-12-13T08:00"), cron=DAILY, ingest=ingest
            )
            assert await runner.poll() == 2
            h1, h2 = all_hits()
            assert h1["outcome"] == "delivered"
            assert (h2["outcome"], h2["detail"], h2["main_event_id"]) == (
                "refused_admission",
                "host_event_limit",
                None,
            )
            # Re-running the same stage does not duplicate the refused stage.
            assert (
                automations.emit_personal_reminders(
                    local("2026-12-14T08:00"), cron=DAILY, ingest=ingest
                )
                == []
            )
            assert await runner.poll() == 0
            assert len(all_hits()) == 2

            # Next deterministic stage (due_1d) fires once admission allows; morning brief unaffected.
            monkeypatch.setattr(main_thread, "HOST_EVENT_LIMIT", 10)
            due_1d = automations.emit_personal_reminders(
                local("2026-12-19T08:00"), cron=DAILY, ingest=ingest
            )
            assert len(due_1d) == 2
            assert automations.emit_brief(
                local("2026-12-19T08:00"), cron=DAILY, ingest=ingest
            )
            assert await runner.poll() == 3
            recent = all_hits()[2:]
            assert [h["outcome"] for h in recent] == ["delivered"] * 3
            assert any(h["kind"] == "morning-brief" for h in recent)
            delivered_ids = {
                h["external_id"] for h in recent if h["kind"] == "personal_reminder"
            }
            assert delivered_ids == {
                f"personal_reminder:commitment:{cmt1['id']}:v1:commitment_due_1d",
                f"personal_reminder:commitment:{cmt2['id']}:v1:commitment_due_1d",
            }

    asyncio.run(asyncio.wait_for(check(), 10))


def test_personal_reminder_host_event_has_no_reply_route_or_direct_send(
    env, monkeypatch
):
    """Deterministic public-contract check across real activity, built-in watcher,
    main-thread host queue, and IMessageAdapter:
    - emits one generic PII-free activity event and one delivered watcher hit;
    - claims one host event with no reply route and exact 4-key watch_hit payload;
    - performs zero direct phone sends and queues zero notice:<event_id> when
      the host-event turn ends without calling message().

    Host-turn message() egress is covered in test_native_agent_message.py and
    test_native_agent_watchers.py; live model compliance is not simulated here."""
    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")

    async def check():
        clock = Clock()
        main, service, adapter, linq, _ = await setup(clock=clock)
        automations.install_builtins()

        person = _create_person(SENTINEL_NAME)
        cmt = pm.change(
            {
                "op": "commitment.create",
                "person_id": person["id"],
                "direction": "operator_to_person",
                "summary": SENTINEL_SUMMARY,
                "due_at": "2026-12-20T12:00:00-05:00",
            },
            now=local("2026-12-01T09:00"),
        )
        expected_extra = {
            "record_type": "commitment",
            "record_id": cmt["id"],
            "record_version": 1,
            "stage": "commitment_due_day",
        }

        with closing(TestClient(activity_app)) as client:
            ingest = _real_activity_ingest(client)
            runner = Runner(
                _ActivityClientAdapter(client),
                host_events(service.enqueue_host_event),
                no_judge,
            )
            assert await runner.poll() == 0

            emitted = automations.emit_personal_reminders(
                local("2026-12-20T08:00"), cron=DAILY, ingest=ingest
            )
            assert len(emitted) == 1
            [stored] = client.get(
                "/activity/api/events", params={"after": 0, "limit": 10}
            ).json()["events"]
            assert stored["source"] == "agent"
            assert stored["kind"] == "personal_reminder"
            assert stored["title"] == "personal reminder due"
            assert stored["extra"] == expected_extra

            assert await runner.poll() == 1
            [hit] = all_hits()
            assert hit["outcome"] == "delivered"
            assert hit["main_event_id"] is not None
            assert hit["messages"] == []

            # Delivery to the main thread never texts directly.
            await drain(adapter, clock)
            assert linq.texts() == []
            assert rows("SELECT id FROM main_thread_messages") == []
            assert rows("SELECT * FROM main_thread_outbound") == []

            # Host event has no reply route and carries only generic watch_hit fields.
            item = await main.claim_next()
            assert item is not None
            assert item.id == hit["main_event_id"]
            assert item.channel == "host"
            ctx = main_thread.host_context(item)
            assert "reply" not in ctx["data"]
            host_ev = ctx["data"]["host_event"]
            assert host_ev["kind"] == "watch_hit"
            assert host_ev["payload"]["watcher"]["name"] == "personal-reminders"
            assert host_ev["payload"]["event"]["source"] == "agent"
            assert host_ev["payload"]["event"]["kind"] == "personal_reminder"
            assert host_ev["payload"]["event"]["title"] == "personal reminder due"
            assert json.loads(host_ev["payload"]["event"]["extra"]) == expected_extra

            # A silent host-event turn texts nothing and queues no notice:<event_id>.
            await main.transition(item.id, "running")
            turn = ReplayTurn(
                "t-rem-0",
                "completed",
                item.delivery_id,
                (("r-rem-0", "web-only host reply"),),
            )
            await main.project("root", None, [turn], turn.id)
            ended = await main.ended(item.id)
            assert ended is not None and ended["reason"] == "completed"
            await drain(adapter, clock)
            assert linq.texts() == []
            assert rows("SELECT id FROM main_thread_messages") == []
            assert rows("SELECT * FROM main_thread_outbound") == []
            assert all_hits()[0]["messages"] == []
            assert (
                rows(
                    "SELECT id FROM main_thread_events "
                    "WHERE channel='host' AND external_message_id LIKE 'notice:%'"
                )
                == []
            )

    asyncio.run(within(check()))


def test_provisioned_agents_md_exposes_personal_reminder_signal_contract():
    """Public provisioning includes the runtime personal_reminder kind and
    opaque extra field names; live model compliance is a residual risk."""
    rules = provision.settings(8107)["AGENTS.md"]
    assert automations.PERSONAL_REMINDER_KIND in rules
    assert "record_type" in rules
    assert "record_id" in rules
    assert "record_version" in rules
    assert "stage" in rules
