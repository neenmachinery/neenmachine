import json
import logging
import threading
import time
from contextlib import closing
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from nm_core.db import connect
from nm_core.errors import SafeError
from nm_svc_activity import neenmachine, runner, store
from nm_svc_activity.app import app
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


def _feed_row(name):
    with closing(connect("activity")) as db:
        row = db.execute(
            "SELECT cursor, status, error FROM source_state WHERE name = ?",
            (runner.feed_source(name),),
        ).fetchone()
    return tuple(row)


def test_feed_cursors_take_over_the_combined_cursor_once(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    combined = {"revision": "r1", "tasks_after": 17, "pages_after": 11}
    with closing(connect("activity")) as db, db:
        db.execute(
            "UPDATE source_state SET cursor = ? WHERE name = 'neenmachine'",
            (json.dumps(combined),),
        )
    runner.initialize_feeds()
    assert [_feed_row(name)[0] for name in neenmachine.FEEDS] == [
        "17",
        "11",
        None,
        None,
    ]

    # The feed goes on from exactly the old cursor: nothing repeats or is skipped.
    reads = []
    monkeypatch.setattr(
        neenmachine, "_poll_tasks", lambda after: (reads.append(after), ([], 18))[1]
    )
    run_poll(runner.feed_source("tasks"), neenmachine.poll_tasks)
    assert reads == [17] and _feed_row("tasks") == ("18", "ok", None)

    # Once: a later start keeps the feed's own cursor.
    runner.initialize_feeds()
    assert _feed_row("tasks")[0] == "18" and _feed_row("pages")[0] == "11"
    assert [row["name"] for row in store.list_sources()["sources"]] == [
        "calendar",
        "email",
        "github",
        "linear",
        "neenmachine",
        "slack",
    ]


def test_page_note_reaches_a_waiter_within_the_feed_interval(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    runner.initialize_feeds()
    note = Event(
        "neenmachine",
        "page_noted",
        "noted Release Notes",
        None,
        "pages",
        None,
        "2026-12-31T10:00:00.000000Z",
        "page_event:7",
        {"page_id": "1" * 32, "version": 2, "note_id": 42},
    )
    first_read, written = threading.Event(), threading.Event()

    def pages(after):
        first_read.set()
        return ([note], 7) if written.is_set() else ([], after)

    def tasks_down(after):
        raise neenmachine.FeedUnavailable("skipping tasks activity: down")

    monkeypatch.setattr(neenmachine, "_poll_pages", pages)
    monkeypatch.setattr(neenmachine, "_poll_tasks", tasks_down)
    monkeypatch.setattr(neenmachine, "_poll_boards", lambda after: ([], after))
    monkeypatch.setattr(neenmachine, "_poll_artifacts", list)
    monkeypatch.setattr(runner, "FEED_FAILURES", 1)
    stop = runner.start_feeds()
    try:
        assert first_read.wait(5)
        written.set()  # the note lands just after a read: the worst case
        with closing(TestClient(app)) as client:
            started = time.monotonic()
            response = client.get(
                "/activity/api/events/wait",
                params={"after": 0, "kind": "page_noted", "timeout": 10},
            )
            elapsed = time.monotonic() - started
    finally:
        stop()
    assert not any(
        thread.name.startswith("activity-feed") for thread in threading.enumerate()
    )
    body = response.json()
    assert [event["external_id"] for event in body["events"]] == ["page_event:7"]
    assert elapsed <= runner.FEED_SECONDS + 1.5
    # A failing feed is recorded and does not stop the others.
    assert _feed_row("tasks") == (None, "failed", "skipping tasks activity: down")
    assert _feed_row("pages")[:2] == ("7", "ok")


def test_a_feed_fails_only_after_three_failed_reads_in_a_row(
    monkeypatch, tmp_path, caplog
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    store.initialize()
    runner.initialize_feeds()
    monkeypatch.setattr(runner, "FEED_SECONDS", 0)
    caplog.set_level(logging.INFO, logger="nm_core.activity.runner")
    seen, stop = [], threading.Event()

    def tasks(after):
        seen.append(_feed_row("tasks")[1])  # the row as the previous reads left it
        if len(seen) == 5:
            stop.set()
            return [], after
        raise neenmachine.FeedUnavailable("skipping tasks activity: slow")

    monkeypatch.setattr(neenmachine, "_poll_tasks", tasks)
    guard = threading.Timer(10, stop.set)  # a missed stop must not hang the suite
    guard.start()
    try:
        runner._run_feed(runner.feed_source("tasks"), neenmachine.poll_tasks, stop)
    finally:
        guard.cancel()
    # Reads 1-3 fail; only the third marks the row; read 5 succeeds.
    assert seen == ["never", "never", "never", "failed", "failed"]
    assert _feed_row("tasks")[1] == "ok"
    messages = [record.message for record in caplog.records]
    assert messages.count("skipping tasks activity: slow") == 1
    assert messages.count("neenmachine:tasks recovered") == 1
