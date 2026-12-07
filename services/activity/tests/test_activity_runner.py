from contextlib import closing
from dataclasses import replace

import pytest
from nm_core.db import connect
from nm_core.errors import SafeError
from nm_svc_activity import store
from nm_svc_activity.model import Event, NotConfigured
from nm_svc_activity.runner import run_poll


def test_poll_isolation_and_idempotence(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    event = Event(
        "github",
        "push",
        "pushed commits",
        None,
        None,
        None,
        "2026-11-30T10:00:00Z",
        "1",
        {},
    )

    def first(cursor):
        assert cursor is None
        return [event], "1"

    def repeated(cursor):
        assert cursor == "1"
        return [replace(event, title="do not overwrite")], "2"

    def failed(cursor):
        assert cursor == "2"
        raise ValueError("not safe to show")

    def not_configured(cursor):
        raise NotConfigured()

    def state(source):
        with closing(connect("activity")) as db:
            return dict(
                db.execute(
                    "SELECT * FROM source_state WHERE name = ?", (source,)
                ).fetchone()
            )

    run_poll("github", first)
    run_poll("github", repeated)
    previous = state("github")
    assert previous["status"] == "ok" and previous["cursor"] == "2"
    assert previous["last_success_at"] is not None

    with pytest.raises(SafeError, match="^github poll failed$"):
        run_poll("github", failed)
    run_poll(
        "neenmachine",
        lambda cursor: (
            [replace(event, source="neenmachine", kind="deploy")],
            "baseline",
        ),
    )
    run_poll("linear", not_configured)
    rows = store.list_events(
        source="github", kinds=set(), q=None, before=None, limit=50
    )["events"]
    assert [row["title"] for row in rows] == [event.title]
    current = state("github")
    assert current["cursor"] == previous["cursor"]
    assert current["last_success_at"] == previous["last_success_at"]
    assert (current["status"], current["error"]) == ("failed", "github poll failed")
    assert state("neenmachine")["cursor"] == "baseline"
    assert (
        state("linear")["status"] == "not_configured"
        and state("linear")["error"] is None
    )
