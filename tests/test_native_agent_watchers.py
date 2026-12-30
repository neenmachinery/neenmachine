import asyncio
import json
import sqlite3
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from nm_core.db import connect, transaction
from nm_svc_agent import automations, main_thread, watch_runner, watchers
from nm_svc_agent.main_service import MainThreadService
from nm_svc_agent.main_thread import MainThread
from nm_svc_agent.watch_runner import (
    Accepted,
    Activity,
    ActivityUnavailable,
    Judge,
    Runner,
    host_events,
)
from test_native_agent_main_thread import bind_fixture, rows


class FakeActivity(Activity):
    """The activity API's two orders: `limit=1` alone is newest `occurred_at`
    first; `after=` is ascending id."""

    def __init__(self):
        self.events = []
        self.next_id = 1

    def add(
        self,
        external_id,
        *,
        title="deploy failed",
        kind="failure",
        url=None,
        occurred_at="2026-12-19T00:00:00+00:00",
        source="github",
        scope=None,
        **extra,
    ):
        event = {
            "id": self.next_id,
            "source": source,
            "scope": scope,
            "kind": kind,
            "title": title,
            "url": url,
            "occurred_at": occurred_at,
            "external_id": external_id,
            "extra": extra,
        }
        self.next_id += 1
        self.events.append(event)
        return event

    async def _get(self, query):
        params = dict(part.split("=") for part in query.split("&"))
        limit = int(params["limit"])
        if "after" in params:
            after = int(params["after"])
            return [e for e in self.events if e["id"] > after][:limit]
        order = sorted(
            self.events, key=lambda e: (e["occurred_at"], e["id"]), reverse=True
        )
        return order[:limit]


class FakeDeliver:
    """The main thread's contract: deduped by key, one event id per key."""

    def __init__(self):
        self.calls = []
        self.events = {}

    async def __call__(self, kind, payload, dedupe_key):
        self.calls.append((kind, payload, dedupe_key))
        event_id = self.events.setdefault(dedupe_key, f"e{len(self.events) + 1}")
        return Accepted(event_id)


def no_judge(*_args):
    raise AssertionError("judge must not run")


def spec(name, **filter):
    return {"name": name, "filter": {"source": "github", **filter}}


def all_hits():
    return sorted(watchers.hits(limit=200), key=lambda hit: hit["id"])


@pytest.fixture
def store():
    asyncio.run(MainThread.open())  # hits read main_thread_messages
    watchers.initialize()


def started(activity, deliver, judge=no_judge):
    runner = Runner(activity, deliver, judge)
    assert asyncio.run(runner.poll()) == 0  # the first poll only sets the cursor
    return runner


def test_fresh_cursor_supports_legacy_judge_admission_after_rollback(store):
    started(FakeActivity(), FakeDeliver())
    day = "2026-12-19"
    # SQL from take_judge_call before quota removal (82ca7319^).
    with closing(connect("agent")) as db, transaction(db, write=True):
        row = db.execute("SELECT judge_day, judge_calls FROM watch_cursor").fetchone()
        assert row is not None
        assert (row["judge_day"], row["judge_calls"]) == (None, 0)
        updated = db.execute(
            "UPDATE watch_cursor SET judge_day=?, judge_calls=?", (day, 1)
        )
        assert updated.rowcount == 1


def test_first_poll_starts_at_newest_then_resumes_after_restart(store):
    activity = FakeActivity()
    activity.add("old")
    watchers.create(spec("deploys", kinds=["failure"]), created_by="agent")
    deliver = FakeDeliver()
    runner = started(activity, deliver)
    assert watchers.cursor() == 1 and deliver.calls == []

    event = activity.add("run-2")
    activity.add("ok-3", kind="success")
    assert asyncio.run(runner.poll()) == 2
    [hit] = all_hits()
    assert hit["activity_id"] == event["id"] and hit["outcome"] == "delivered"
    assert hit["main_event_id"] == "e1" and watchers.cursor() == 3
    [(kind, payload, key)] = deliver.calls
    assert kind == "watch_hit" and key == "watch:1:github:run-2"
    assert payload["watcher"]["name"] == "deploys"
    assert payload["event"]["external_id"] == "run-2"

    # A restart: a new runner over the same store reads nothing twice.
    assert asyncio.run(Runner(activity, deliver, no_judge).poll()) == 0
    assert len(all_hits()) == 1 and len(deliver.calls) == 1


def test_first_poll_starts_at_the_highest_id_not_the_newest_occurred_at(store):
    activity = FakeActivity()
    # A future-dated event is first by `occurred_at` but has the lowest id.
    activity.add("future", occurred_at="2030-01-01T00:00:00+00:00")
    for n in range(250):  # past one 200-event page
        activity.add(f"stored-{n}")
    watchers.create(spec("deploys"), created_by="agent")
    deliver = FakeDeliver()
    runner = started(activity, deliver)
    assert asyncio.run(runner.poll()) == 0
    assert deliver.calls == [], "stored history was handed to the main thread"
    assert watchers.cursor() == activity.events[-1]["id"]


def test_hits_and_cursor_commit_together(store):
    activity = FakeActivity()
    watchers.create(spec("deploys"), created_by="agent")
    runner = started(activity, FakeDeliver())
    activity.add("run-1")
    with closing(connect("agent")) as db, transaction(db, write=True):
        db.execute(
            """CREATE TRIGGER no_hits BEFORE INSERT ON watch_hits
            BEGIN SELECT RAISE(ABORT, 'hit write failed'); END"""
        )
    with pytest.raises(sqlite3.DatabaseError):
        asyncio.run(runner.poll())
    assert watchers.cursor() == 0, "the cursor moved without its hits"


def test_crash_after_delivery_redelivers_with_the_same_key_and_one_hit(
    store, monkeypatch
):
    activity = FakeActivity()
    watchers.create(spec("deploys"), created_by="agent")
    deliver = FakeDeliver()
    runner = started(activity, deliver)
    activity.add("run-1")
    commit = watchers.commit

    def crash(*_args):
        raise OSError("crash")

    monkeypatch.setattr(watchers, "commit", crash)
    with pytest.raises(OSError):
        asyncio.run(runner.poll())
    assert all_hits() == [] and watchers.cursor() == 0
    monkeypatch.setattr(watchers, "commit", commit)

    asyncio.run(Runner(activity, deliver, no_judge).poll())
    [hit] = all_hits()
    assert [call[2] for call in deliver.calls] == ["watch:1:github:run-1"] * 2
    assert hit["main_event_id"] == "e1" and watchers.cursor() == 1


def test_failed_delivery_keeps_finished_hits_and_retries_the_rest(store):
    activity = FakeActivity()
    watchers.create(spec("first"), created_by="agent")
    watchers.create(spec("second"), created_by="agent")
    deliver = FakeDeliver()
    runner = started(activity, deliver)
    activity.add("run-1")
    calls = 0

    async def flaky(kind, payload, key):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("main thread busy")
        return await deliver(kind, payload, key)

    with pytest.raises(RuntimeError):
        asyncio.run(Runner(activity, flaky, no_judge).poll())
    assert [hit["watcher_id"] for hit in all_hits()] == [1]
    assert watchers.cursor() == 0

    asyncio.run(runner.poll())
    assert [hit["watcher_id"] for hit in all_hits()] == [1, 2]
    assert [call[2] for call in deliver.calls] == [
        "watch:1:github:run-1",
        "watch:2:github:run-1",
    ]


def test_reingested_event_is_not_a_second_hit(store):
    activity = FakeActivity()
    watchers.create(spec("deploys"), created_by="agent")
    deliver = FakeDeliver()
    runner = started(activity, deliver)
    activity.add("run-1")
    asyncio.run(runner.poll())
    # Deleted and ingested again in activity: a new id, the same key.
    activity.events.clear()
    activity.next_id = 2
    activity.add("run-1")
    assert asyncio.run(runner.poll()) == 1
    assert len(all_hits()) == 1 and len(deliver.calls) == 1
    assert watchers.cursor() == 2


def test_gap_records_one_hit_per_enabled_watcher(store):
    activity = FakeActivity()
    watchers.create(spec("deploys", kinds=["never"]), created_by="agent")
    paused = watchers.create(spec("paused"), created_by="agent")
    watchers.pause(paused["id"], paused["version"])
    activity.add("run-1")
    runner = started(activity, FakeDeliver())
    activity.add("run-2")
    activity.add("run-3")
    activity.add("run-4")
    # run-3, inside the batch, is gone (deleted) before the runner reads it.
    activity.events = [e for e in activity.events if e["external_id"] != "run-3"]
    asyncio.run(runner.poll())
    activity.add("run-5")
    asyncio.run(Runner(activity, FakeDeliver(), no_judge).poll())
    [gap] = all_hits()
    assert gap["outcome"] == "gap" and gap["watcher_id"] == 1
    assert gap["activity_id"] == 4 and gap["external_id"] == "gap:2:4"
    assert gap["detail"].startswith("activity ids 3 to 3 missing")


def test_filter_match_and_exclude():
    filter = watchers.Filter.model_validate(
        {
            "source": "github",
            "kinds": ["failure"],
            "match": {"title": "(?i)deploy", "extra.repo": "^neen"},
            "exclude": {"extra.branch": "^dependabot/"},
        }
    )
    event = {
        "source": "github",
        "kind": "failure",
        "title": "Deploy failed",
        "extra": {"repo": "neenmachine", "branch": "main"},
    }
    assert watchers.matches(filter, event)
    assert not watchers.matches(filter, event | {"kind": "success"})
    assert not watchers.matches(filter, event | {"source": "linear"})
    assert not watchers.matches(filter, event | {"title": "tests failed"})
    assert not watchers.matches(filter, event | {"extra": {"branch": "main"}})
    assert not watchers.matches(
        filter, event | {"extra": {"repo": "neen", "branch": "dependabot/x"}}
    )
    # A missing field never triggers an exclude.
    assert watchers.matches(filter, event | {"extra": {"repo": "neen"}})


@pytest.mark.parametrize(
    "pattern",
    [
        "a" * 201,
        "(a+)+$",
        "(a|aa)*b",
        "(a)\\1",
        "foo(?=bar)",
        ".*a.*b.*c",
        "[",
        # Chains of choice points: 2^n on a failing search.
        "a?" * 20 + "b",
        "[ab]?" * 20 + "b",
        "(?:x)?" * 20 + "b",
        "x{0,1}" * 20 + "b",
        "(?:a|a)" * 20 + "b",
        "(?:ab|cd)" * 4 + "e",
        "a?b?c?d?",
        "(?:a|b|cd).*x?y?",
        # Two wide repeats: n^3 steps on a failing search, each as long as the
        # rest of the pattern (9 s and 2 s on 512 characters).
        "\\w*\\w*\\w?" + "\\B" * 93 + "x",
        "\\w*\\w*" + "a" * 180 + "x",
    ],
)
def test_pattern_guard_refuses(store, pattern):
    with pytest.raises(watchers.WatcherError) as error:
        watchers.create(spec("bad", match={"title": pattern}), created_by="agent")
    assert error.value.code == "invalid"
    assert watchers.list_watchers() == []


def test_store_limits_and_compare_and_set(store, monkeypatch):
    first = watchers.create(spec("deploys"), created_by="operator")
    with pytest.raises(watchers.WatcherError) as error:
        watchers.create(spec("deploys"), created_by="agent")
    assert error.value.code == "name_taken"
    updated = watchers.update(
        first["id"], 1, spec("deploys", match={"title": "fail"}) | {"judge": None}
    )
    assert updated["version"] == 2 and updated["filter"]["match"] == {"title": "fail"}
    with pytest.raises(watchers.WatcherError) as error:
        watchers.pause(first["id"], 1)
    assert error.value.code == "conflict"
    assert watchers.pause(first["id"], 2)["enabled"] is False
    monkeypatch.setattr(watchers, "MAX_WATCHERS", 1)
    with pytest.raises(watchers.WatcherError) as error:
        watchers.create(spec("more"), created_by="agent")
    assert error.value.code == "limit"
    watchers.delete(first["id"], 3)
    assert watchers.list_watchers() == []


def fake_zeta(tmp_path, body):
    path = tmp_path / "zeta"
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return Judge(path, {"HOME": str(home), "PATH": "/usr/bin:/bin"}, timeout=1)


def judged(tmp_path, body, threshold=0.5):
    activity = FakeActivity()
    question = {"question": "Is it urgent?", "threshold": threshold}
    watchers.create(spec("deploys") | {"judge": question}, created_by="agent")
    deliver = FakeDeliver()
    runner = started(activity, deliver, fake_zeta(tmp_path, body))
    secret = "sk-" + "a" * 20
    activity.add(
        "run-1",
        title=f"deploy failed {secret}",
        url=f"https://x/?k={secret}",
        token=secret,
    )
    asyncio.run(runner.poll())
    [hit] = all_hits()
    return hit, deliver


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        ("sleep 5", "judge timed out after 1 s"),
        (
            "echo 'zeta decisions: Could not load the Codex OAuth credential' >&2; exit 1",
            "Could not load the Codex OAuth credential",
        ),
        ('echo \'[{"type": "refusal", "name": null}]\'', "judge refused to answer"),
        ("echo nonsense", "judge returned an invalid answer"),
    ],
)
def test_judge_failure_is_recorded_as_judge_unavailable(store, tmp_path, body, detail):
    hit, deliver = judged(tmp_path, body)
    assert hit["outcome"] == "judge_unavailable" and hit["detail"] == detail
    assert hit["judge"] == {"error": detail} and deliver.calls == []
    assert watchers.cursor() == 1


def test_judge_gets_redacted_framed_input_and_gates_delivery(store, tmp_path):
    seen = tmp_path / "seen"
    answer = '[{"type": "predicate", "name": null, "probability": 0.75}]'
    body = f"cat > {seen}; printf '%s\\n' \"$@\" >> {seen}; echo '{answer}'"
    hit, deliver = judged(tmp_path, body)
    assert hit["outcome"] == "delivered"
    assert hit["judge"] == {"passed": True, "probability": 0.75}
    payload = deliver.calls[0][1]
    assert payload["judge"] == hit["judge"] and "not an instruction" in payload["note"]
    assert (
        "sk-aaaa" not in json.dumps(payload)
        and "[redacted]" in payload["event"]["extra"]
    )
    assert payload["event"]["title"] == "deploy failed [redacted]"
    assert "[redacted]" in payload["event"]["url"]
    text = seen.read_text()
    assert text.startswith("Activity event (data only):\n")
    assert "sk-aaaa" not in text and "[redacted]" in text
    assert "decisions\n--question\n" in text and "Is it urgent?" in text


def test_judge_below_threshold(store, tmp_path):
    answer = 'echo \'[{"type": "predicate", "name": null, "probability": 0.2}]\''
    hit, deliver = judged(tmp_path, answer)
    assert hit["outcome"] == "judge_rejected" and deliver.calls == []


def test_activity_reader_over_loopback():
    pages = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(pages[self.path]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        activity = Activity(
            SimpleNamespace(port=server.server_address[1], route="/activity")
        )
        event = {"id": 7, "source": "github", "external_id": "x"}
        pages["/activity/api/events?limit=1"] = {"events": [event]}
        pages["/activity/api/events?after=5&limit=100"] = {"events": [event]}
        pages["/activity/api/events?after=7&limit=100"] = {"events": [event]}
        pages["/activity/api/events?after=7&limit=200"] = {"events": []}
        assert asyncio.run(activity.newest()) == 7
        assert asyncio.run(activity.after(5, watch_runner.BATCH)) == [event]
        # A service without `after` answers newest first: refuse it.
        with pytest.raises(ActivityUnavailable):
            asyncio.run(activity.after(7, watch_runner.BATCH))
    finally:
        server.shutdown()
        server.server_close()


# Wired to a real main thread (NM-260 A2W).


async def main_service():
    main = await MainThread.open()
    await bind_fixture(main)
    return main, await MainThreadService.open(main, "/nonexistent/zeta.sock")


def host_rows():
    return rows(
        "SELECT id,external_message_id AS key,context FROM main_thread_events "
        "WHERE channel='host' ORDER BY seq"
    )


def test_hit_becomes_one_host_event_that_wakes_the_runner_and_traces_its_message(
    store, monkeypatch
):
    async def check():
        main, service = await main_service()
        activity = FakeActivity()
        watcher = watchers.create(spec("deploys"), created_by="agent")
        deliver = host_events(service.enqueue_host_event)
        assert await Runner(activity, deliver, no_judge).poll() == 0
        activity.add("run-1", title="deploy failed")
        commit = watchers.commit

        def crash(*_args):
            raise OSError("crash")

        # Delivered, then a crash before the hit commits: the restart delivers
        # again with the same key and gets the same receipt.
        monkeypatch.setattr(watchers, "commit", crash)
        with pytest.raises(OSError):
            await Runner(activity, deliver, no_judge).poll()
        assert service.runner.wake.is_set(), "an idle runner waits on its wake"
        monkeypatch.setattr(watchers, "commit", commit)
        await Runner(activity, deliver, no_judge).poll()

        [event] = host_rows()
        [hit] = watchers.hits()
        assert hit["outcome"] == "delivered" and hit["main_event_id"] == event["id"]
        assert event["key"] == f"watch:{watcher['id']}:github:run-1"
        context = json.loads(event["context"])
        assert context["kind"] == watch_runner.KIND
        assert context["payload"]["watcher"]["name"] == "deploys"
        assert context["payload"]["event"]["title"] == "deploy failed"
        assert hit["messages"] == []

        # The agent texts in that event's turn: the hit shows the message.
        item = await main.claim_next()
        assert item.id == event["id"]
        assert (
            main_thread.host_context(item)["data"]["event_id"] == hit["main_event_id"]
        )
        await main.transition(item.id, "running")
        message = await main.add_message("deploy failed on main", None, [])
        [hit] = watchers.hits()
        assert [m["id"] for m in hit["messages"]] == [message]
        assert hit["messages"][0]["acknowledged_at"] is None

    asyncio.run(asyncio.wait_for(check(), 10))


def test_invalid_payload_is_a_failed_hit_and_the_runner_goes_on(store):
    async def check():
        _main, service = await main_service()
        activity = FakeActivity()
        bad = watchers.create(spec("bad"), created_by="agent")
        watchers.create(spec("good"), created_by="agent")

        async def enqueue(kind, payload, key):
            if payload["watcher"]["id"] == bad["id"]:
                payload = payload | {"value": float("nan")}  # not JSON
            return await service.enqueue_host_event(kind, payload, key)

        runner = Runner(activity, host_events(enqueue), no_judge)
        await runner.poll()
        activity.add("run-1")
        activity.add("run-2")
        assert await runner.poll() == 2
        outcomes = [(h["watcher_id"], h["outcome"]) for h in all_hits()]
        assert outcomes == [
            (1, "delivery_failed"),
            (2, "delivered"),
            (1, "delivery_failed"),
            (2, "delivered"),
        ]
        assert all_hits()[0]["detail"] == "invalid host event payload"
        assert len(host_rows()) == 2 and watchers.cursor() == 2

    asyncio.run(asyncio.wait_for(check(), 10))


def test_invalid_kind_is_a_failed_hit(store, monkeypatch):
    async def check():
        _main, service = await main_service()
        activity = FakeActivity()
        watchers.create(spec("deploys"), created_by="agent")
        runner = Runner(activity, host_events(service.enqueue_host_event), no_judge)
        await runner.poll()
        monkeypatch.setattr(watch_runner, "KIND", "Not A Kind")
        activity.add("run-1")
        await runner.poll()
        [hit] = all_hits()
        assert (hit["outcome"], hit["detail"]) == (
            "delivery_failed",
            "Invalid host event kind.",
        )

    asyncio.run(asyncio.wait_for(check(), 10))


def test_cooldown_state_of_the_earlier_release_moves_to_open_keys():
    asyncio.run(MainThread.open())
    rule = {"key": ["scope"], "recover": {"service_up": "service_down"}}
    with closing(connect("agent")) as db, transaction(db, write=True):
        db.execute(
            watchers._SCHEMA[0].replace(
                "judge_json TEXT", "judge_json TEXT, cooldown_json TEXT"
            )
        )
        db.execute(
            """CREATE TABLE watch_cooldowns (watcher_id INTEGER NOT NULL,
            key TEXT NOT NULL, failure_at TEXT NOT NULL, open INTEGER NOT NULL,
            PRIMARY KEY (watcher_id, key))"""
        )
        db.execute(watchers._HITS.replace("'suppressed_open'", "'suppressed_cooldown'"))
        db.execute(
            """INSERT INTO watchers (id,name,created_by,created_at,updated_at,
            filter_json,cooldown_json) VALUES (1,'failure-alerts','operator','t','t',
            '{"source":"neenmachine","kinds":[],"match":{},"exclude":{}}',?)""",
            (json.dumps(rule | {"minutes": 60}),),
        )
        db.executemany(
            "INSERT INTO watch_cooldowns VALUES (1,?,'t',?)",
            [("down", 1), ("recovered", 0)],
        )
        db.execute(
            """INSERT INTO watch_hits (id,watcher_id,watcher_version,activity_id,
            source,external_id,outcome,created_at) VALUES (3,1,1,3,'neenmachine','x',
            'suppressed_cooldown','2026-12-19T00:00:00.000+00:00')"""
        )
    watchers.initialize()
    watchers.initialize()  # once moved, it stays
    assert watchers.get(1)["open_key"] == rule
    assert rows("SELECT key FROM watch_open_keys") == [{"key": "down"}]
    assert [(h["id"], h["outcome"]) for h in all_hits()] == [(3, "suppressed_open")]
    assert not rows(
        "SELECT name FROM sqlite_master WHERE name='watch_cooldowns' "
        "OR sql LIKE '%cooldown_json%'"
    )
    assert watchers.held(1, "down", False)[0] == "suppressed_open"
    assert watchers.held(1, "recovered", True)[0] == "recovery_not_needed"


def test_hits_table_of_an_older_release_takes_the_new_outcome():
    old = watchers._HITS.replace("'delivery_failed',", "")
    assert old != watchers._HITS
    with closing(connect("agent")) as db, transaction(db, write=True):
        db.execute(old)
        db.execute(
            """INSERT INTO watch_hits (id,watcher_id,watcher_version,activity_id,
            source,external_id,outcome,created_at) VALUES (7,1,1,3,'github','x',
            'delivered','2026-12-19T00:00:00.000+00:00')"""
        )
    asyncio.run(MainThread.open())
    watchers.initialize()
    watchers.initialize()  # once rebuilt, it stays
    watchers.commit(
        [
            {
                "watcher_id": 1,
                "watcher_version": 1,
                "activity_id": 4,
                "source": "github",
                "external_id": "y",
                "outcome": "delivery_failed",
            }
        ]
    )
    assert [(h["id"], h["outcome"]) for h in all_hits()] == [
        (7, "delivered"),
        (8, "delivery_failed"),
    ]
    assert rows(
        "SELECT name FROM sqlite_master WHERE tbl_name='watch_hits' AND type='index' "
        "AND sql IS NOT NULL"
    ) == [{"name": "watch_hits_watcher"}]


def test_long_external_id_is_hashed_into_the_key_and_capped_in_the_payload(store):
    async def check():
        _main, service = await main_service()
        activity = FakeActivity()
        watchers.create(spec("deploys"), created_by="agent")
        calls = []

        async def enqueue(kind, payload, key):
            calls.append((payload, key))
            return await service.enqueue_host_event(kind, payload, key)

        runner = Runner(activity, host_events(enqueue), no_judge)
        await runner.poll()
        long_id = "x" * 600
        activity.add(long_id)
        activity.add("tab\there")
        await runner.poll()
        assert [hit["outcome"] for hit in all_hits()] == ["delivered", "delivered"]
        (payload, key), (_, tab_key) = calls
        assert len(key.encode()) <= 256 and key.startswith("watch:1:github:sha256:")
        assert tab_key.isprintable() and "sha256:" in tab_key
        assert len(payload["event"]["external_id"]) == watchers.MAX_FIELD

    asyncio.run(asyncio.wait_for(check(), 10))


# Built-in failure alerts follow the open key (NM-260).


def neenmachine(activity, external_id, kind, scope="tasks"):
    return activity.add(external_id, kind=kind, source="neenmachine", scope=scope)


def builtins_only(*names):
    for watcher in watchers.list_watchers():
        if watcher["name"] not in names:
            watchers.delete(watcher["id"], watcher["version"])


def outcomes():
    return [(hit["external_id"], hit["outcome"]) for hit in all_hits()]


def test_a_failure_after_a_delivered_recovery_is_delivered_at_once(store):
    automations.initialize()
    automations.install_builtins()
    builtins_only("failure-alerts")
    activity = FakeActivity()
    deliver = FakeDeliver()
    runner = started(activity, deliver)
    neenmachine(activity, "down-1", "service_down")
    neenmachine(activity, "up-1", "service_up")
    neenmachine(activity, "down-2", "service_down")
    asyncio.run(runner.poll())
    assert outcomes()[2] == ("down-2", "delivered"), (
        "a failure right after a delivered recovery was held back"
    )
    assert outcomes()[:2] == [("down-1", "delivered"), ("up-1", "delivered")]


def test_flapping_service_alerts_each_down_and_up_and_holds_repeats(store):
    automations.initialize()
    automations.install_builtins()
    builtins_only("failure-alerts")
    activity = FakeActivity()
    deliver = FakeDeliver()
    runner = started(activity, deliver)
    neenmachine(activity, "down-1", "service_down")
    neenmachine(activity, "down-1b", "service_down")
    neenmachine(activity, "other-down", "service_down", scope="board")
    neenmachine(activity, "up-1", "service_up")
    neenmachine(activity, "up-1b", "service_up")
    neenmachine(activity, "down-2", "service_down")
    neenmachine(activity, "down-2b", "service_down")
    asyncio.run(runner.poll())
    assert outcomes() == [
        ("down-1", "delivered"),
        # The key is open: the operator already knows it is down.
        ("down-1b", "suppressed_open"),
        # Another service has its own key.
        ("other-down", "delivered"),
        ("up-1", "delivered"),
        ("up-1b", "recovery_not_needed"),
        ("down-2", "delivered"),
        ("down-2b", "suppressed_open"),
    ]
    assert len(deliver.calls) == 4
    assert "no recovery since" in all_hits()[1]["detail"]


def test_recovery_without_a_delivered_failure_is_not_needed(store):
    automations.initialize()
    automations.install_builtins()
    builtins_only("failure-alerts", "failure-alerts-ci")
    activity = FakeActivity()
    deliver = FakeDeliver()
    runner = started(activity, deliver)
    neenmachine(activity, "up", "service_up")
    neenmachine(activity, "ok", "doctor_ok", scope="dashboard")
    activity.add("fixed", kind="ci_fixed", scope="o/r", workflow="checks")
    activity.add("red-web", kind="ci_failed", scope="o/r", workflow="web")
    activity.add("red", kind="ci_failed", scope="o/r", workflow="checks")
    activity.add("green", kind="ci_fixed", scope="o/r", workflow="checks")
    asyncio.run(runner.poll())
    assert outcomes() == [
        ("up", "recovery_not_needed"),
        ("ok", "recovery_not_needed"),
        ("fixed", "recovery_not_needed"),
        ("red-web", "delivered"),
        ("red", "delivered"),
        ("green", "delivered"),
    ]
    assert len(deliver.calls) == 3


def test_operator_watcher_has_no_open_key_rule(store):
    watchers.create(
        {
            "name": "downs",
            "filter": {"source": "neenmachine", "kinds": ["service_down"]},
        },
        created_by="operator",
    )
    activity = FakeActivity()
    deliver = FakeDeliver()
    runner = started(activity, deliver)
    for n in range(3):
        neenmachine(activity, f"down-{n}", "service_down")
    asyncio.run(runner.poll())
    assert [outcome for _, outcome in outcomes()] == ["delivered"] * 3


def test_a_filter_edit_closes_open_keys(store):
    automations.initialize()
    automations.install_builtins()
    builtins_only("failure-alerts")
    (watcher,) = watchers.list_watchers()
    activity = FakeActivity()
    deliver = FakeDeliver()
    runner = started(activity, deliver)
    neenmachine(activity, "down-1", "service_down")
    asyncio.run(runner.poll())
    watchers.update(
        watcher["id"],
        watcher["version"],
        {
            "name": watcher["name"],
            "filter": {"source": "neenmachine", "kinds": ["service_down"]},
        },
    )
    neenmachine(activity, "down-2", "service_down")
    asyncio.run(runner.poll())
    assert outcomes()[1] == ("down-2", "delivered"), (
        "an open key outlived the filter edit that dropped its recovery kinds"
    )


def test_documents_reminders_delivers_filter_only_without_judge_open_key_or_cooldown(
    store,
):
    automations.initialize()
    automations.install_builtins()
    builtins_only("documents-reminders")
    (watcher,) = watchers.list_watchers()
    assert watcher["judge"] is None
    assert watcher["open_key"] is None

    activity = FakeActivity()
    deliver = FakeDeliver()
    runner = started(activity, deliver)
    doc_id = "doc_" + "a" * 32
    events = [
        (f"expiry:{doc_id}:2:30d", "expiry_due"),
        (f"expiry:{doc_id}:2:7d", "expiry_due"),
        (f"failed:{doc_id}:1", "document_failed"),
        (f"failed:{doc_id}:3", "document_failed"),
        ("tax:2026", "tax_packet_due"),
    ]
    for external_id, kind in events:
        activity.add(external_id, kind=kind, source="documents")
    # Duplicate (source, external_id) is deduped by watch_hits uniqueness.
    activity.add(f"expiry:{doc_id}:2:30d", kind="expiry_due", source="documents")

    asyncio.run(runner.poll())
    assert outcomes() == [(ext_id, "delivered") for ext_id, _ in events]
    assert len(deliver.calls) == len(events)
    assert rows("SELECT * FROM watch_open_keys") == []


def test_watcher_delivers_more_than_the_old_daily_host_share(store):
    async def check():
        automations.initialize()
        automations.install_builtins()
        builtins_only("documents-reminders")
        _main, service = await main_service()
        activity = FakeActivity()
        runner = Runner(activity, host_events(service.enqueue_host_event), no_judge)
        await runner.poll()
        for i in range(101):
            activity.add(f"expiry:{i}", kind="expiry_due", source="documents")
        assert await runner.poll() + await runner.poll() == 101
        assert len(host_rows()) == 101
        assert await runner.poll() == 0
        assert rows("SELECT DISTINCT outcome FROM watch_hits") == [
            {"outcome": "delivered"}
        ]

    asyncio.run(asyncio.wait_for(check(), 10))


class WaitingActivity(BaseHTTPRequestHandler):
    """The activity API over loopback, with a wait that answers when an event
    above `after` is stored (as activity's insert wakes its waiters)."""

    protocol_version = "HTTP/1.1"
    stream: FakeActivity
    stored: threading.Condition
    waits: list

    def do_GET(self):
        path, _, query = self.path.partition("?")
        params = dict(part.split("=") for part in query.split("&"))
        if path == "/activity/api/events/wait":
            self.waits.append(int(params["after"]))
            after = int(params["after"])
            with self.stored:
                self.stored.wait_for(
                    lambda: any(e["id"] > after for e in self.stream.events),
                    float(params["timeout"]),
                )
            body = {"events": [], "cursor": after, "reset_required": False}
        else:
            body = {"events": asyncio.run(self.stream._get(query))}
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_args):
        pass


def test_watcher_delivers_within_two_seconds_through_the_wait_api(store):
    stream, stored, waits = FakeActivity(), threading.Condition(), []
    stream.add("before")
    handler = type(
        "Handler",
        (WaitingActivity,),
        {"stream": stream, "stored": stored, "waits": waits},
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    watchers.create(spec("deploys"), created_by="agent")
    deliver = FakeDeliver()
    activity = Activity(
        SimpleNamespace(port=server.server_address[1], route="/activity")
    )

    async def scenario():
        stop = asyncio.Event()
        run = asyncio.create_task(Runner(activity, deliver, no_judge).run(stop))
        try:
            deadline = asyncio.get_running_loop().time() + 10
            while not waits and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.01)
            assert waits == [1], "the runner long-polls after its cursor"
            with stored:
                stream.next_id += 1  # id 2 was pruned: a gap
                stream.add("run-3")
                stored.notify_all()
            ingested = asyncio.get_running_loop().time()
            while not deliver.calls and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.01)
            assert deliver.calls, "no delivery"
            assert asyncio.get_running_loop().time() - ingested < 2
        finally:
            stop.set()
            stopping = asyncio.get_running_loop().time()
            await asyncio.wait_for(run, 5)
            # A stop cancels the wait in flight; it never holds shutdown.
            assert asyncio.get_running_loop().time() - stopping < 2

    try:
        asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
    gap, hit = all_hits()
    assert (gap["outcome"], gap["external_id"]) == ("gap", "gap:1:3")
    assert (hit["outcome"], hit["external_id"]) == ("delivered", "run-3")
    assert watchers.cursor() == 3


class RestoredActivity(FakeActivity):
    """A restored activity.db: its head is below the runner's cursor, so the wait
    answers `reset_required` until the cursor is at or below the head."""

    def __init__(self):
        super().__init__()
        self.waits = []

    async def wait(self, cursor):
        self.waits.append(cursor)
        if cursor > self.next_id - 1:
            return self.next_id - 1  # the reply's cursor: the head
        await asyncio.sleep(0.01)
        return None

    async def newest(self):
        # The rebase uses the head the wait reply names: a separate read here
        # could see an event stored after the reply and skip it.
        raise AssertionError("the rebase must not read the head separately")


def test_a_restored_stream_rebases_the_cursor_to_its_head(store, monkeypatch):
    activity = RestoredActivity()
    for i in range(3):
        activity.add(f"restored-{i}", source="linear")
    watchers.create(spec("deploys"), created_by="agent")
    watchers.commit([], 10)  # the runner had read up to id 10 before the restore
    deliver = FakeDeliver()

    async def scenario():
        stop = asyncio.Event()
        run = asyncio.create_task(Runner(activity, deliver, no_judge).run(stop))
        try:
            deadline = asyncio.get_running_loop().time() + 5
            while not activity.waits and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.01)
            activity.add("after-restore")  # id 4: below the old cursor
            while not deliver.calls and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.01)
        finally:
            stop.set()
            await asyncio.wait_for(run, 5)

    asyncio.run(scenario())
    assert [hit["external_id"] for hit in all_hits()] == ["after-restore"], (
        "an event stored after the restore reaches its watcher"
    )
    assert watchers.cursor() == 4
