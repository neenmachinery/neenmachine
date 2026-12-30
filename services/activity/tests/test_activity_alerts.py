import json
from contextlib import closing
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from nm_core import github as gh
from nm_core.db import connect
from nm_svc_activity import github, neenmachine, store
from nm_svc_activity.runner import run_poll

_REPO = "example-org/example-repo"


def _stored(source: str) -> list[tuple[str, dict]]:
    with closing(connect("activity")) as db:
        rows = db.execute(
            "SELECT kind, extra FROM events WHERE source = ? ORDER BY id", (source,)
        ).fetchall()
    return [(row["kind"], json.loads(row["extra"])) for row in rows]


@pytest.fixture
def checks(tmp_path, monkeypatch):
    """Poll neenmachine through the runner with a settable dashboard /api/checks."""
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_ACTIVITY_DISK_LOW_PERCENT", "0")
    store.initialize()
    state = {"doctor": None, "backup": {"newest_at": None}}

    def dashboard(path="/api/services"):
        if path == "/api/checks":
            return json.loads(json.dumps(state))
        return {"revision": "r1", "services": []}

    monkeypatch.setattr(neenmachine, "_dashboard", dashboard)
    clock = {"now": datetime(2026, 12, 18, 12, 0, tzinfo=UTC)}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    monkeypatch.setattr(neenmachine, "datetime", Clock)

    def poll(**changes):
        """One poll; every poll reads the cursor from the store, as after a restart."""
        if "now" in changes:
            clock["now"] = changes.pop("now")
        state.update(changes)
        run_poll("neenmachine", neenmachine.poll)
        return [kind for kind, _ in _stored("neenmachine")]

    return poll


def _doctor(minute: int, failed: list[str]) -> dict:
    return {
        "checked_at": f"2026-12-18T12:{minute:02d}:00+00:00",
        "exit_status": int(bool(failed)),
        "failed_checks": failed,
    }


def test_doctor_fires_once_per_edge_and_never_on_first_observation(checks):
    assert checks() == [], "no doctor result yet"
    assert checks(doctor=_doctor(1, ["backup"])) == [], "first observation is silent"
    assert checks(doctor=_doctor(2, ["backup"])) == [], "the failure holds"
    assert checks(doctor=_doctor(3, [])) == ["doctor_ok"]
    assert checks(doctor=_doctor(4, [])) == ["doctor_ok"]
    assert checks(doctor=_doctor(5, ["Serve status"])) == ["doctor_ok", "doctor_failed"]
    assert checks() == ["doctor_ok", "doctor_failed"], "same result polled again"
    # A newly failing check is a new edge; one recovering among failures is not.
    assert checks(doctor=_doctor(6, ["Serve status", "backup"])) == [
        "doctor_ok",
        "doctor_failed",
        "doctor_failed",
    ]
    assert checks(doctor=_doctor(7, ["backup"])) == [
        "doctor_ok",
        "doctor_failed",
        "doctor_failed",
    ]
    assert _stored("neenmachine")[-1][1] == {
        "failed_checks": "Serve status, backup",
        "failed_count": 2,
    }


def test_unreadable_checks_keep_the_edge_state(checks, monkeypatch):
    checks(doctor=_doctor(1, ["backup"]))
    original = neenmachine._dashboard

    def down(path="/api/services"):
        if path == "/api/checks":
            raise OSError("dashboard checks unavailable")
        return original(path)

    monkeypatch.setattr(neenmachine, "_dashboard", down)
    assert checks() == []
    monkeypatch.setattr(neenmachine, "_dashboard", original)
    assert checks() == [], "the failure state survived the outage"
    assert checks(doctor=_doctor(2, [])) == ["doctor_ok"]


def test_backup_stale_and_ok_fire_once_per_edge(checks):
    start = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    newest = (start - timedelta(hours=35)).isoformat()
    assert checks(backup={"newest_at": newest}) == [], "first observation is silent"
    assert checks(now=start + timedelta(minutes=59)) == []
    assert checks(now=start + timedelta(hours=1, minutes=1)) == ["backup_stale"]
    assert checks(now=start + timedelta(hours=5)) == ["backup_stale"], "still stale"
    # No readable backup is unknown, not a change.
    assert checks(backup={"newest_at": None}) == ["backup_stale"]
    fresh = (start + timedelta(hours=5)).isoformat()
    assert checks(backup={"newest_at": fresh}) == ["backup_stale", "backup_ok"]
    assert checks(now=start + timedelta(hours=6)) == ["backup_stale", "backup_ok"]


def test_first_observation_of_an_already_stale_backup_is_silent(checks):
    old = datetime(2026, 12, 1, tzinfo=UTC).isoformat()
    assert checks(backup={"newest_at": old}) == []
    assert checks() == []


def _run(
    run_id: int, name: str, conclusion: str | None, status="completed", event="push"
) -> dict:
    return {
        "id": run_id,
        "name": name,
        "head_sha": "1" * 40,
        "status": status,
        "conclusion": conclusion,
        "event": event,
        "repository": {"full_name": _REPO},
    }


@pytest.fixture
def ci(tmp_path, monkeypatch):
    """Poll github through the runner with settable main-branch workflow runs."""
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("NM_HOME", raising=False)
    active = [_REPO]
    monkeypatch.setattr(gh.GitHub, "active_repos", lambda self, **_: list(active))
    monkeypatch.setattr(
        gh.GitHub, "repo_events", lambda self, repo, cursor: ([], cursor)
    )
    store.initialize()
    runs: list[dict] = []
    sent: list[str] = []

    def get(endpoint, accept=None, *, client, deadline=None):
        if endpoint.startswith(f"repos/{_REPO}/actions/runs?status=completed"):
            return {"workflow_runs": []}, {}  # ci_completed: test_activity_github.py
        sent.append(endpoint)
        assert endpoint.startswith(f"repos/{_REPO}/actions/runs?branch=main")
        if isinstance(runs, Exception):
            raise runs
        # GitHub's `event` query key keeps only runs of that trigger.
        query = parse_qs(urlsplit(endpoint).query)
        kept = [r for r in runs if r["event"] in query.get("event", [r["event"]])]
        return {"workflow_runs": list(reversed(kept))}, {}

    monkeypatch.setattr(gh, "_get", get)

    def poll(*new_runs):
        runs.extend(new_runs)
        run_poll("github", github.poll)
        return [kind for kind, _ in _stored("github")]

    poll.active = active
    return poll, sent


def test_ci_fires_once_per_workflow_color_change(ci):
    poll, sent = ci
    assert poll(_run(1, "ci", "failure"), _run(2, "docs", "success")) == [], (
        "first observation sets state silently, even when red"
    )
    assert poll(_run(3, "ci", "failure")) == [], "red holds"
    assert poll(_run(4, "ci", None, status="in_progress")) == []
    assert poll(_run(5, "ci", "cancelled")) == [], "cancelled decides nothing"
    assert poll(_run(6, "ci", "success")) == ["ci_fixed"]
    assert poll(_run(7, "docs", "timed_out")) == ["ci_fixed", "ci_failed"]
    assert poll() == ["ci_fixed", "ci_failed"], "same runs polled again"
    assert poll(_run(8, "docs", "failure")) == ["ci_fixed", "ci_failed"]
    assert poll(_run(9, "new-workflow", "failure")) == ["ci_fixed", "ci_failed"]
    assert _stored("github")[-1][1] == {
        "workflow": "docs",
        "run_id": 7,
        "head_sha": "1" * 40,
        "branch": "main",
    }
    assert len(sent) == 9, "one GET of the newest page per repo per poll"


def test_fork_pull_request_run_from_a_branch_named_main_is_not_main_ci(ci):
    poll, _ = ci
    assert poll(_run(1, "ci", "success")) == []
    assert poll(_run(2, "ci", "failure", event="pull_request")) == [], (
        "a fork's pull_request run on its own main is not main CI"
    )
    assert poll(_run(3, "ci", "success")) == []


def test_legacy_events_cursor_is_dropped_and_ci_starts_silent(ci, monkeypatch):
    poll, _ = ci
    seen = []
    monkeypatch.setattr(
        gh.GitHub,
        "repo_events",
        lambda self, repo, cursor: (seen.append(cursor) or [], "917"),
    )
    # The old user-events cursor names no repo: each repo starts at its newest item.
    with closing(connect("activity")) as db, db:
        db.execute("UPDATE source_state SET cursor = '916' WHERE name = 'github'")
    assert poll(_run(1, "ci", "failure")) == []
    assert poll(_run(2, "ci", "success")) == ["ci_fixed"]
    assert seen == [None, "917"]


def test_a_red_repo_stays_polled_after_it_leaves_the_active_list(ci):
    poll, sent = ci
    assert poll(_run(1, "ci", "failure")) == []
    poll.active.clear()  # no push for two weeks: active_repos no longer lists it
    assert poll(_run(2, "ci", "success")) == ["ci_fixed"]
    assert poll(_run(3, "ci", "failure")) == ["ci_fixed"], "green and quiet: dropped"
    assert len(sent) == 2


def test_failed_ci_read_keeps_the_state(ci, monkeypatch):
    poll, _ = ci
    poll(_run(1, "ci", "failure"))

    def broken(*args, **kwargs):
        raise gh.GitHubError("timeout", "GitHub request timed out")

    monkeypatch.setattr(gh, "_get", broken)
    assert poll() == []
    with closing(connect("activity")) as db:
        cursor = db.execute(
            "SELECT cursor FROM source_state WHERE name = 'github'"
        ).fetchone()[0]
    assert json.loads(cursor)["ci"] == {_REPO: {"ci": "red"}}
