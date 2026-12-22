"""NM-267 S3: deterministic personal reminders through schedule, activity, watcher, and message()."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import closing
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nm_core.cron import parse_cron
from nm_core.db import connect
from nm_core.manifest import discover, load_manifest
from nm_core.scheduler import _resolve
from nm_core.web import REPO_ROOT
from nm_svc_activity import store as activity_store
from nm_svc_activity.app import app as activity_app
from nm_svc_agent import (
    automations,
    main_thread,
    message_tool,
    provision,
    watchers,
)
from nm_svc_agent import personal_manager as pm
from nm_svc_agent.main_service import MainThreadService
from nm_svc_agent.main_thread import MainThread, ReplayTurn
from nm_svc_agent.steps import Call
from nm_svc_agent.tools import MCP_PATH, NM_QUERY, Tools
from nm_svc_agent.watch_runner import Activity, Runner, host_events
from test_native_agent_imessage import Clock, setup, within
from test_native_agent_main_thread import bind_fixture, rows
from test_native_agent_media import drain, runner_for_writes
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


def _mcp_query(client: TestClient, resource: str, params: dict) -> dict:
    frame = {
        "id": 1,
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {
            "name": NM_QUERY,
            "arguments": {"resource": resource, "params": params},
        },
    }
    resp = client.post(MCP_PATH, json=frame)
    assert resp.status_code == 200, resp.text
    return json.loads(resp.json()["result"]["content"][0]["text"])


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

    assert pm.due(local("2026-12-05T08:00")) == []
    assert [(s.record_id, s.stage) for s in pm.due(local("2026-12-06T08:00"))] == [
        (cadence["id"], "contact_7d")
    ]
    assert [
        (s.record_id, s.stage) for s in pm.due(local("2026-12-08T08:00"))
    ] == sorted([(cadence["id"], "contact_7d"), (weekly["id"], "contact_lapsed")])
    assert [
        (s.record_id, s.stage) for s in pm.due(local("2026-12-13T08:00"))
    ] == sorted([(cadence["id"], "contact_lapsed"), (weekly["id"], "contact_lapsed")])

    # Recording a new contact bumps version and resets the cadence window.
    [old_lapsed] = [
        s for s in pm.due(local("2026-12-13T08:00")) if s.record_id == cadence["id"]
    ]
    pm.change(
        {
            "op": "person.update",
            "id": cadence["id"],
            "last_contact_at": "2026-12-13T10:00:00-05:00",
        },
        expected_version=1,
        now=local("2026-12-13T10:00"),
    )
    assert [
        s for s in pm.due(local("2027-01-16T08:00")) if s.record_id == cadence["id"]
    ] == []
    [v2_warn] = [
        s for s in pm.due(local("2027-01-17T08:00")) if s.record_id == cadence["id"]
    ]
    [v2_lapse] = [
        s for s in pm.due(local("2027-01-24T08:00")) if s.record_id == cadence["id"]
    ]
    assert v2_warn.stage == "contact_7d" and v2_warn.record_version == 2
    assert v2_lapse.stage == "contact_lapsed" and v2_lapse.record_version == 2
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


# --- 3. Real activity + watcher + main-thread scratch end-to-end tests --------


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
            for forbidden in (
                SENTINEL_NAME,
                SENTINEL_ALIAS,
                SENTINEL_SUMMARY,
                "1985",
                "12-21",
                "11-10",
            ):
                assert forbidden not in surfaces

    asyncio.run(asyncio.wait_for(check(), 10))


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
            assert any(cmt1["id"] in ext and "due_1d" in ext for ext in delivered_ids)
            assert any(cmt2["id"] in ext and "due_1d" in ext for ext in delivered_ids)

    asyncio.run(asyncio.wait_for(check(), 10))


def test_end_to_end_stale_completed_canceled_deleted_suppress_and_current_texts_only_via_message(
    env, monkeypatch
):
    """End-to-end scratch check over real activity, watcher, main thread, MCP
    nm_query + message(), and IMessageAdapter + fake Linq:
    - stale/completed/canceled/deleted records suppress message() with zero
      direct send and zero notice:<event_id>;
    - a current record texts ONLY via one observed explicit message() call."""
    monkeypatch.setenv("NM_AGENT_IMESSAGE_ENABLED", "true")

    async def check():
        clock = Clock()
        main, service, adapter, linq, _ = await setup(clock=clock)
        pm.initialize()
        watchers.initialize()
        automations.initialize()
        automations.install_builtins()

        # Bind real MCP Tools endpoint for nm_query re-reads.
        tools = Tools({m.name: m for m in discover(REPO_ROOT)})
        auth = tools.begin_main(main.conversation_id, None)[0]["headers"]
        mcp_app = FastAPI()
        mcp_app.post(MCP_PATH)(tools.endpoint)

        person = _create_person(SENTINEL_NAME, birthday_month=12, birthday_day=20)
        c_stale = pm.change(
            {
                "op": "commitment.create",
                "person_id": person["id"],
                "direction": "operator_to_person",
                "summary": "Will be edited before turn",
                "due_at": "2026-12-20T12:00:00-05:00",
            },
            now=local("2026-12-01T09:00"),
        )
        c_done = pm.change(
            {
                "op": "commitment.create",
                "person_id": person["id"],
                "direction": "operator_to_person",
                "summary": "Will be completed before turn",
                "due_at": "2026-12-20T12:00:00-05:00",
            },
            now=local("2026-12-01T09:00"),
        )
        c_canceled = pm.change(
            {
                "op": "commitment.create",
                "person_id": person["id"],
                "direction": "person_to_operator",
                "summary": "Will be canceled before turn",
                "due_at": "2026-12-20T12:00:00-05:00",
            },
            now=local("2026-12-01T09:00"),
        )
        c_deleted = pm.change(
            {
                "op": "commitment.create",
                "person_id": person["id"],
                "direction": "operator_to_person",
                "summary": "Will be deleted before turn",
                "due_at": "2026-12-20T12:00:00-05:00",
            },
            now=local("2026-12-01T09:00"),
        )
        c_silent = pm.change(
            {
                "op": "commitment.create",
                "person_id": person["id"],
                "direction": "operator_to_person",
                "summary": "Current but silent host turn",
                "due_at": "2026-12-20T12:00:00-05:00",
            },
            now=local("2026-12-01T09:00"),
        )

        with (
            closing(TestClient(activity_app)) as act_client,
            TestClient(mcp_app, headers=auth) as mcp_client,
        ):
            ingest = _real_activity_ingest(act_client)
            runner = Runner(
                _ActivityClientAdapter(act_client),
                host_events(service.enqueue_host_event),
                no_judge,
            )
            await runner.poll()

            emitted = automations.emit_personal_reminders(
                local("2026-12-20T08:00"), cron=DAILY, ingest=ingest
            )
            assert len(emitted) == 6  # 5 commitments + 1 birthday
            assert await runner.poll() == 6

            # Mutate four commitments AFTER event creation and watcher enqueue.
            pm.change(
                {
                    "op": "commitment.update",
                    "id": c_stale["id"],
                    "due_at": "2026-12-28T12:00:00-05:00",
                },
                expected_version=1,
                now=local("2026-12-20T08:01"),
            )
            pm.change(
                {"op": "commitment.complete", "id": c_done["id"]},
                expected_version=1,
                now=local("2026-12-20T08:01"),
            )
            pm.change(
                {
                    "op": "commitment.update",
                    "id": c_canceled["id"],
                    "status": "canceled",
                },
                expected_version=1,
                now=local("2026-12-20T08:01"),
            )
            pm.change(
                {"op": "commitment.delete", "id": c_deleted["id"]},
                expected_version=1,
                now=local("2026-12-20T08:01"),
            )

            # Process all 6 queued watch_hit host events through the real main thread.
            last_turn_id = None
            birthday_hit_event_id = None
            suppressed_ids = {
                c_stale["id"],
                c_done["id"],
                c_canceled["id"],
                c_deleted["id"],
            }
            observed_suppressed: set[str] = set()

            for turn_num in range(6):
                item = await main.claim_next()
                assert item is not None and item.channel == "host"
                ctx = main_thread.host_context(item)
                assert "reply" not in ctx["data"]
                host_ev = ctx["data"]["host_event"]
                assert host_ev["kind"] == "watch_hit"
                assert host_ev["payload"]["watcher"]["name"] == "personal-reminders"
                assert host_ev["payload"]["event"]["kind"] == "personal_reminder"
                extra = json.loads(host_ev["payload"]["event"]["extra"])
                assert set(extra) == {
                    "record_type",
                    "record_id",
                    "record_version",
                    "stage",
                }

                await main.transition(item.id, "running")
                resource = (
                    "commitment.get"
                    if extra["record_type"] == "commitment"
                    else "person.get"
                )
                current = _mcp_query(mcp_client, resource, {"id": extra["record_id"]})

                is_current = (
                    "error" not in current
                    and current["version"] == extra["record_version"]
                    and (
                        extra["record_type"] != "commitment"
                        or current["status"] == "active"
                    )
                )

                steps: tuple[Call, ...] = ()
                if not is_current:
                    observed_suppressed.add(extra["record_id"])
                    if extra["record_id"] == c_deleted["id"]:
                        assert current["error"]["code"] == "not_found"
                    elif extra["record_id"] == c_done["id"]:
                        assert current["status"] == "completed"
                    elif extra["record_id"] == c_canceled["id"]:
                        assert current["status"] == "canceled"
                    else:
                        assert current["version"] == 2
                elif extra["record_id"] == c_silent["id"]:
                    # Current record where the turn emits web reply only (no message()):
                    # proves there is no direct send and no silent-turn host notice.
                    pass
                else:
                    assert extra["record_id"] == person["id"]
                    assert extra["stage"] == "birthday_day"
                    # Nothing texted before explicit message() call.
                    await drain(adapter, clock)
                    assert linq.texts() == []
                    birthday_hit_event_id = item.id
                    msg = await runner_for_writes(service)._mutate(
                        message_tool.prepare(
                            {
                                "text": f"reminder: {current['display_name']}'s birthday is today."
                            }
                        ),
                        ["h"],
                    )
                    steps = (
                        Call(
                            0,
                            "msg-bday",
                            "nm__message",
                            {
                                "text": f"reminder: {current['display_name']}'s birthday is today."
                            },
                            False,
                            "done",
                            {"content": json.dumps({"ok": True, "receipt": msg})},
                        ),
                    )

                turn = ReplayTurn(
                    f"t-rem-{turn_num}",
                    "completed",
                    item.delivery_id,
                    ((f"r-rem-{turn_num}", "web-only host reply never texted"),),
                    steps=steps,
                )
                await main.project("root", last_turn_id, [turn], turn.id)
                last_turn_id = turn.id

            await drain(adapter, clock)
            assert observed_suppressed == suppressed_ids
            # Exactly ONE text reached Linq: the single observed message() call.
            assert linq.texts() == [f"reminder: {SENTINEL_NAME}'s birthday is today."]
            assert len(rows("SELECT id FROM main_thread_messages")) == 1
            # Host-event turns never enqueue notice:<event_id> reminders.
            assert (
                rows(
                    "SELECT id FROM main_thread_events "
                    "WHERE channel='host' AND external_message_id LIKE 'notice:%'"
                )
                == []
            )
            # Watch hit traces the single message() call on the birthday hit only.
            hits_by_event = {h["main_event_id"]: h for h in all_hits()}
            assert birthday_hit_event_id is not None
            for ev_id, hit in hits_by_event.items():
                if ev_id == birthday_hit_event_id:
                    assert len(hit["messages"]) == 1
                    assert hit["messages"][0]["acknowledged_at"] is not None
                else:
                    assert hit["messages"] == []

    asyncio.run(within(check()))


def test_provisioned_agents_md_has_personal_reminder_host_rule_and_preserves_s2_and_nm265():
    rendered = provision.settings(8107)
    rules = rendered["AGENTS.md"]
    section = (
        rules.split(
            "## Personal reminders (`agent` event, kind `personal_reminder`)\n", 1
        )[1]
        .split("\n## Failure alerts", 1)[0]
        .lower()
    )
    assert "record_id" in section
    assert "record_version" in section
    assert "commitment.get" in section and "person.get" in section
    assert "message()" in section
    assert "quiet" not in section
    assert "## Self-improvement review" in rules
    assert "People and commitments:" in rules
