import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest
from fastapi.testclient import TestClient
from nm_core import runs
from nm_core.runs import Runs
from nm_core.scheduler import _resolve, run_scheduler
from nm_svc_board import storage, trash
from nm_svc_board.app import app, manifest
from test_board import AGENT, batch, rectangle
from test_stream import create, next_event, parse_frame, server, sse, work

API = "/board/api"


@pytest.fixture
def client():
    with TestClient(app) as value:
        yield value


def new_board(client, title, shapes=()):
    board = client.post(f"{API}/boards", json={"title": title}).json()
    if shapes:
        response = client.post(
            f"{API}/boards/{board['id']}/apply",
            json=batch([rectangle(s, x=i * 200) for i, s in enumerate(shapes)]),
        )
        assert response.status_code == 200, response.text
    return board["id"]


def counts(board_id):
    with closing(storage._connection()) as db:
        return [
            db.execute(
                f"SELECT count(*) FROM {table} WHERE {key}=?", (board_id,)
            ).fetchone()[0]
            for table, key in (
                ("boards", "id"),
                ("board_elements", "board_id"),
                ("board_operations", "board_id"),
            )
        ]


def assert_trashed(response, board_id):
    assert response.status_code == 410, response.text
    assert response.json() == {
        "code": "board_trashed",
        "detail": f"board {board_id} is in trash; restore it at /board?view=trash.",
    }


def test_trash_hides_board_and_restore_keeps_revision_and_history(client):
    kept = new_board(client, "kept")
    board = new_board(client, "Draft plan", ["a", "b"])
    path = f"{API}/boards/{board}"
    history = client.get(path + "/history").json()
    operation = history["items"][0]["operation_id"]
    presence = client.post(path + "/presence", json={"status": "x"}, headers=AGENT)

    entry = client.delete(path)
    assert entry.status_code == 200, entry.text
    entry = entry.json()
    deleted = datetime.fromisoformat(entry["deleted_at"])
    assert entry == {
        "id": board,
        "title": "Draft plan",
        "deleted_at": entry["deleted_at"],
        "purge_at": (deleted + timedelta(days=30))
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z"),
    }
    listed = client.get(f"{API}/boards").json()
    assert [b["id"] for b in listed["items"]] == [kept] and listed["total"] == 1

    presence_id = presence.json()["presence_id"]
    for response in (
        client.get(path + "/scene"),
        client.get(path + "/read"),
        client.get(path + "/history"),
        client.get(path + "/render.png?revision=1"),
        client.post(path + "/apply", json=batch([rectangle("c", x=900)])),
        client.post(f"{path}/operations/{operation}/undo", json={}),
        client.post(path + "/presence", json={"status": "x"}, headers=AGENT),
        client.patch(
            f"{path}/presence/{presence_id}", json={"status": "y"}, headers=AGENT
        ),
        client.get(f"{path}/watch?after=0&presence_id={presence_id}", headers=AGENT),
        client.patch(path, json={"title": "renamed in trash"}),
        client.delete(path),
    ):
        assert_trashed(response, board)
    assert counts(board) == [1, 2, 1]

    found = client.get(f"{API}/trash", params={"q": "draft"}).json()
    assert found == {"items": [entry], "total": 1, "limit": 50, "offset": 0}
    assert client.get(f"{API}/trash", params={"q": "%"}).json()["total"] == 0
    missing = client.post(f"{API}/trash/{kept}/restore")
    assert missing.status_code == 404 and missing.json()["code"] == "not_in_trash"

    restored = client.post(f"{API}/trash/{board}/restore")
    assert restored.status_code == 200, restored.text
    assert restored.json() == {
        "id": board,
        "title": "Draft plan",
        "revision": 1,
        "updated_at": history["items"][0]["occurred_at"],
    }
    assert client.get(path + "/history").json() == history
    assert client.get(f"{API}/trash").json()["total"] == 0
    assert client.get(f"{API}/boards").json()["total"] == 2
    assert (
        client.post(path + "/apply", json=batch([rectangle("c", x=900)])).json()[
            "board_revision"
        ]
        == 2
    )


def test_permanent_delete_cascades_only_trashed_boards(client):
    board = new_board(client, "gone", ["a", "b"])
    other = new_board(client, "other", ["a"])
    active = client.delete(f"{API}/trash/{other}")
    assert active.status_code == 404 and active.json()["code"] == "not_in_trash"
    client.delete(f"{API}/boards/{board}")
    assert counts(board) == [1, 2, 1]

    assert client.delete(f"{API}/trash/{board}").status_code == 204
    assert counts(board) == [0, 0, 0]
    assert counts(other) == [1, 1, 1]
    gone = client.get(f"{API}/boards/{board}/read")
    assert gone.status_code == 404 and gone.json()["code"] == "board_not_found"
    assert client.delete(f"{API}/trash/{board}").status_code == 404


def test_purge_expired_deletes_only_boards_trashed_over_30_days(client):
    now = datetime.now(UTC)
    old, recent, active = (
        new_board(client, name, ["a"]) for name in ("old", "recent", "active")
    )
    for board, age in (
        (old, timedelta(days=30, minutes=1)),
        (recent, timedelta(days=29)),
    ):
        client.delete(f"{API}/boards/{board}")
        with storage._transaction(write=True) as db:
            db.execute(
                "UPDATE boards SET deleted_at=? WHERE id=?",
                (trash._stamp(now - age), board),
            )

    # The manifest scheduler calls the target with no arguments.
    assert _resolve("nm_svc_board.trash:purge_expired")() == 1
    assert counts(old) == [0, 0, 0]
    assert counts(recent) == [1, 1, 1] and counts(active) == [1, 1, 1]
    assert trash.purge_expired() == 0


def test_scheduled_purge_runs_at_0430_and_board_restarts(monkeypatch):
    assert [(j.name, j.cron, j.target) for j in manifest.schedule] == [
        ("purge-trash", "30 4 * * *", "nm_svc_board.trash:purge_expired")
    ]
    # The app's own scheduler holds the lock; stop it before driving one by hand.
    with TestClient(app) as client:
        old = new_board(client, "old", ["a"])
        client.delete(f"{API}/boards/{old}")
    with storage._transaction(write=True) as db:
        db.execute("UPDATE boards SET deleted_at='2000-01-01T00:00:00.000Z'")

    monkeypatch.setenv("NM_TZ", "UTC")
    stop, now = Event(), datetime(2026, 12, 8, 4, 29, tzinfo=UTC)

    def advance(seconds):
        nonlocal now
        if now.minute == 30:
            stop.set()  # the job ran; end the loop on its next wait
        now += timedelta(seconds=seconds)
        return stop.is_set()

    monkeypatch.setattr(stop, "wait", advance)
    run_scheduler(manifest, stop, clock=lambda: now)

    [receipt] = Runs(manifest).recent()
    assert (receipt.schedule, receipt.status) == ("purge-trash", "succeeded")
    assert counts(old) == [0, 0, 0]
    with closing(storage._connection()) as db:
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_schema")}
    assert set(runs.SCHEMA_OBJECTS) <= names
    # The board shape check accepts the run tables on the next start.
    with TestClient(app) as again:
        assert again.get(f"{API}/boards").status_code == 200


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_open_watch_ends_with_board_trashed_and_presence_drops(anyio_backend):
    async with server() as client:
        board = (await create(client))["id"]
        other = (await create(client))["id"]
        path = f"{API}/boards/{board}"
        watching = await work(client, path)
        idle = await work(client, path)
        elsewhere = await work(client, f"{API}/boards/{other}")
        async with sse(board, 0, watching) as take:
            assert parse_frame(await take())["event"] == "snapshot"
            assert (await client.delete(path)).status_code == 200
            error = await next_event(take)
            assert error == {
                "event": "error",
                "data": {
                    "status": 410,
                    "code": "board_trashed",
                    "detail": f"board {board} is in trash; restore it at /board?view=trash.",
                },
            }
            assert await asyncio.wait_for(take(), 3) == ""
        assert app.state.notifier.waiters == {}
        assert app.state.presence.snapshot(board) == []
        assert set(app.state.presence.sessions) == {elsewhere}
        assert idle not in app.state.presence.sessions
