import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from nm_svc_board import collaboration, storage, trash
from nm_svc_board.app import app
from nm_svc_board.model import MAX_INTEGER, Author, BoardError
from test_board import AGENT, batch, rectangle

API = "/board/api"
EVENTS = f"{API}/events"


@pytest.fixture
def client():
    with TestClient(app) as value:
        yield value


def event_rows():
    with closing(storage._connection()) as db:
        return [
            dict(row)
            for row in db.execute("SELECT * FROM activity_events ORDER BY id ASC")
        ]


def board_row(board_id):
    with closing(storage._connection()) as db:
        row = db.execute("SELECT * FROM boards WHERE id=?", (board_id,)).fetchone()
        return dict(row) if row is not None else None


def apply_batch(elements, summary="add shapes"):
    return {**batch(elements), "summary": summary}


def test_all_five_board_mutations_emit_exact_wire_and_context_contracts(client):
    assert client.get(EVENTS).json() == {
        "events": [],
        "next_after": 0,
        "has_more": False,
    }

    # 1. board_created (human with Serve login)
    created = client.post(
        f"{API}/boards",
        json={"title": "Release plan"},
        headers={"tailscale-user-login": "owner@example.test"},
    )
    assert created.status_code == 201, created.text
    board_id = created.json()["id"]

    # 2. board_renamed (agent with Serve login)
    renamed = client.patch(
        f"{API}/boards/{board_id}",
        json={"title": "Release plan v2"},
        headers=AGENT | {"tailscale-user-login": "owner@example.test"},
    )
    assert renamed.status_code == 200, renamed.text

    # 3. board_updated via apply (local human without Serve login)
    applied = client.post(
        f"{API}/boards/{board_id}/apply",
        json=apply_batch([rectangle("a")], summary="add kickoff box"),
    )
    assert applied.status_code == 200, applied.text
    apply_op_id = applied.json()["operation_id"]

    # 4. board_updated via undo
    undone = client.post(
        f"{API}/boards/{board_id}/operations/{apply_op_id}/undo",
        json={},
        headers={"tailscale-user-login": "reviewer@example.test"},
    )
    assert undone.status_code == 200, undone.text
    undo_op_id = undone.json()["operation_id"]

    # 5. board_trashed (null author)
    trashed = client.delete(f"{API}/boards/{board_id}")
    assert trashed.status_code == 200, trashed.text

    # 6. board_restored (null author)
    restored = client.post(f"{API}/trash/{board_id}/restore")
    assert restored.status_code == 200, restored.text

    feed_response = client.get(EVENTS)
    assert feed_response.status_code == 200
    assert feed_response.headers["cache-control"] == "no-store"
    feed = feed_response.json()
    assert set(feed) == {"events", "next_after", "has_more"}
    assert feed["has_more"] is False
    events = feed["events"]
    assert len(events) == 6
    assert feed["next_after"] == events[-1]["id"]
    assert [e["id"] for e in events] == [1, 2, 3, 4, 5, 6]

    for event in events:
        assert set(event) == {
            "id",
            "kind",
            "object_id",
            "event_title",
            "author",
            "occurred_at",
            "metadata",
        }
        assert "title" not in event
        assert event["object_id"] == board_id
        assert len(event["occurred_at"]) == 27 and event["occurred_at"].endswith("Z")
        if event["author"] is not None:
            assert set(event["author"]) == {"name", "login"}
            assert isinstance(event["author"]["name"], str) and event["author"]["name"]

    assert [
        (e["kind"], e["event_title"], e["author"], e["metadata"]) for e in events
    ] == [
        (
            "board_created",
            "created Release plan",
            {"name": "owner@example.test", "login": "owner@example.test"},
            {"object_title": "Release plan", "revision": 0},
        ),
        (
            "board_renamed",
            "renamed board to Release plan v2",
            {"name": "crawler", "login": "owner@example.test"},
            {"object_title": "Release plan v2", "revision": 0},
        ),
        (
            "board_updated",
            "updated Release plan v2",
            {"name": "local", "login": None},
            {
                "change_summary": "add kickoff box",
                "object_title": "Release plan v2",
                "operation_id": apply_op_id,
                "revision": 1,
            },
        ),
        (
            "board_updated",
            "updated Release plan v2",
            {"name": "reviewer@example.test", "login": "reviewer@example.test"},
            {
                "change_summary": "undo: add kickoff box",
                "object_title": "Release plan v2",
                "operation_id": undo_op_id,
                "revision": 2,
            },
        ),
        (
            "board_trashed",
            "moved Release plan v2 to trash",
            None,
            {"object_title": "Release plan v2", "revision": 2},
        ),
        (
            "board_restored",
            "restored Release plan v2",
            None,
            {"object_title": "Release plan v2", "revision": 2},
        ),
    ]

    # Verify canonical storage encoding (sorted keys, compact separators, UTF-8).
    for row, event in zip(event_rows(), events, strict=True):
        expected_json = json.dumps(
            event["metadata"],
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        assert row["metadata_json"] == expected_json

    # Verify live context for every event kind keeps immutable change facts while
    # showing current board title/revision/url/render_url.
    current_board = client.get(f"{API}/boards/{board_id}/read").json()
    expected_board_summary = {
        "id": board_id,
        "title": "Release plan v2",
        "revision": 2,
        "updated_at": current_board["updated_at"],
        "url": f"/board/{board_id}",
        "render_url": f"/board/api/boards/{board_id}/render.png?revision=2",
    }
    expected_changes = [
        {"type": "created", "revision": 0, "object_title": "Release plan"},
        {"type": "renamed", "revision": 0, "object_title": "Release plan v2"},
        {
            "type": "updated",
            "revision": 1,
            "operation_id": apply_op_id,
            "object_title": "Release plan v2",
            "change_summary": "add kickoff box",
        },
        {
            "type": "updated",
            "revision": 2,
            "operation_id": undo_op_id,
            "object_title": "Release plan v2",
            "change_summary": "undo: add kickoff box",
        },
        {"type": "trashed", "revision": 2, "object_title": "Release plan v2"},
        {"type": "restored", "revision": 2, "object_title": "Release plan v2"},
    ]
    for event, expected_change in zip(events, expected_changes, strict=True):
        ctx = client.get(f"{EVENTS}/{event['id']}/context")
        assert ctx.status_code == 200, ctx.text
        assert ctx.headers["cache-control"] == "no-store"
        assert ctx.json() == {
            "type": "board_live",
            "event": event,
            "board": expected_board_summary,
            "change": expected_change,
        }


def test_context_variants_for_trashed_and_purged_boards(client):
    board = client.post(f"{API}/boards", json={"title": "Lifecycle board"}).json()
    board_id = board["id"]
    applied = client.post(
        f"{API}/boards/{board_id}/apply",
        json=apply_batch([rectangle("r1")], summary="draw box"),
    ).json()
    create_id, update_id = 1, 2

    # Move to trash -> context returns 200 board_trashed (never 410), /board/trash, render_url=None.
    assert client.delete(f"{API}/boards/{board_id}").status_code == 200
    current = board_row(board_id)
    trashed_ctx = client.get(f"{EVENTS}/{update_id}/context")
    assert trashed_ctx.status_code == 200, trashed_ctx.text
    assert trashed_ctx.json() == {
        "type": "board_trashed",
        "event": client.get(EVENTS).json()["events"][1],
        "board": {
            "id": board_id,
            "title": "Lifecycle board",
            "revision": 1,
            "updated_at": current["updated_at"],
            "url": "/board/trash",
            "render_url": None,
        },
        "change": {
            "type": "updated",
            "revision": 1,
            "operation_id": applied["operation_id"],
            "object_title": "Lifecycle board",
            "change_summary": "draw box",
        },
    }

    # Manual purge emits NO event and preserves activity_events; context returns 200 board_purged.
    events_before_purge = client.get(EVENTS).json()["events"]
    assert client.delete(f"{API}/trash/{board_id}").status_code == 204
    assert client.get(EVENTS).json()["events"] == events_before_purge

    purged_ctx = client.get(f"{EVENTS}/{create_id}/context")
    assert purged_ctx.status_code == 200, purged_ctx.text
    assert purged_ctx.json() == {
        "type": "board_purged",
        "event": events_before_purge[0],
        "board": None,
        "change": {
            "type": "created",
            "revision": 0,
            "object_title": "Lifecycle board",
        },
    }

    # Scheduled purge_expired also emits NO event and leaves event readable as board_purged.
    expired = client.post(f"{API}/boards", json={"title": "Expired board"}).json()
    expired_id = expired["id"]
    assert client.delete(f"{API}/boards/{expired_id}").status_code == 200
    before_scheduled = client.get(EVENTS).json()["events"]
    with storage._transaction(write=True) as db:
        db.execute(
            "UPDATE boards SET deleted_at=? WHERE id=?",
            (
                trash._stamp(datetime.now(UTC) - timedelta(days=31)),
                expired_id,
            ),
        )
    assert trash.purge_expired() == 1
    assert client.get(EVENTS).json()["events"] == before_scheduled
    expired_event_id = before_scheduled[-1]["id"]
    expired_ctx = client.get(f"{EVENTS}/{expired_event_id}/context")
    assert expired_ctx.status_code == 200
    assert expired_ctx.json()["type"] == "board_purged"
    assert expired_ctx.json()["board"] is None
    assert expired_ctx.json()["change"] == {
        "type": "trashed",
        "revision": 0,
        "object_title": "Expired board",
    }


def test_excluded_operations_and_failures_emit_zero_events(client):
    board = client.post(f"{API}/boards", json={"title": "Quiet board"}).json()
    board_id = board["id"]
    path = f"{API}/boards/{board_id}"
    applied = client.post(
        f"{path}/apply", json=apply_batch([rectangle("a")], summary="add a")
    ).json()
    op_id = applied["operation_id"]
    baseline = client.get(EVENTS).json()["events"]
    assert len(baseline) == 2

    # Presence lifecycle (create, update, delete) emits zero events.
    pres = client.post(f"{path}/presence", json={"status": "editing"}, headers=AGENT)
    assert pres.status_code == 201
    pid = pres.json()["presence_id"]
    assert (
        client.patch(
            f"{path}/presence/{pid}", json={"status": "still editing"}, headers=AGENT
        ).status_code
        == 200
    )
    assert client.delete(f"{path}/presence/{pid}", headers=AGENT).status_code == 200

    # Render PNG emits zero events.
    assert client.get(f"{path}/render.png?revision=1").status_code == 200

    # Validation failures, no-ops, conflicts, 404, 410 emit zero events.
    assert client.post(f"{API}/boards", json={"title": "   "}).status_code == 422
    assert client.post(f"{API}/boards", json={"title": "bad\ntitle"}).status_code == 422
    assert (
        client.post(f"{API}/boards", json={"title": "bad\u200btitle"}).status_code
        == 422
    )
    assert client.patch(path, json={"title": "bad\x00title"}).status_code == 422
    assert (
        client.patch(f"{API}/boards/{'0' * 32}", json={"title": "nope"}).status_code
        == 404
    )
    # No-op apply (updating element to identical state).
    same_a = client.get(f"{path}/read").json()["elements"][0]["element"]
    noop = client.post(
        f"{path}/apply",
        json={
            "operations": [
                {"op": "update", "id": "a", "if_revision": 1, "element": same_a}
            ],
            "summary": "no change",
        },
    )
    assert noop.status_code == 422
    # Element conflict (409).
    conflict = client.post(
        f"{path}/apply",
        json={
            "operations": [{"op": "delete", "id": "a", "if_revision": 99}],
            "summary": "stale delete",
        },
    )
    assert conflict.status_code == 409
    # Invalid / overlong summary (422).
    assert (
        client.post(
            f"{path}/apply", json=apply_batch([rectangle("b")], summary="   ")
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"{path}/apply", json=apply_batch([rectangle("b")], summary="x" * 501)
        ).status_code
        == 422
    )
    # Missing operation undo (404).
    assert client.post(f"{path}/operations/{'f' * 32}/undo", json={}).status_code == 404
    # Restore active board (404) and purge active board (404).
    assert client.post(f"{API}/trash/{board_id}/restore").status_code == 404
    assert client.delete(f"{API}/trash/{board_id}").status_code == 404

    assert client.get(EVENTS).json()["events"] == baseline

    # Undo conflict (409) after undo emits zero extra events.
    assert client.post(f"{path}/operations/{op_id}/undo", json={}).status_code == 200
    after_undo = client.get(EVENTS).json()["events"]
    assert len(after_undo) == 3
    assert client.post(f"{path}/operations/{op_id}/undo", json={}).status_code == 409
    assert client.get(EVENTS).json()["events"] == after_undo

    # Trashed board mutations (410) emit zero extra events.
    assert client.delete(path).status_code == 200
    after_trash = client.get(EVENTS).json()["events"]
    assert len(after_trash) == 4
    assert client.patch(path, json={"title": "blocked"}).status_code == 410
    assert client.post(f"{path}/apply", json=batch([rectangle("c")])).status_code == 410
    assert client.delete(path).status_code == 410
    assert client.get(EVENTS).json()["events"] == after_trash


def test_overlong_or_invalid_identity_fails_before_any_write(client):
    board = client.post(f"{API}/boards", json={"title": "Keep me"}).json()
    board_id = board["id"]
    path = f"{API}/boards/{board_id}"
    applied = client.post(
        f"{path}/apply", json=apply_batch([rectangle("a")], summary="seed")
    ).json()
    op_id = applied["operation_id"]
    baseline_events = client.get(EVENTS).json()["events"]
    baseline_board = board_row(board_id)

    bad_headers = [
        # Human without X-Neenmachine-Author: login becomes name (>100 chars fails, no truncation).
        {"tailscale-user-login": "u" * 101},
        # Agent with X-Neenmachine-Author: login > 320 chars fails, no truncation.
        {"X-Neenmachine-Author": "agent", "tailscale-user-login": "l" * 321},
        # Non-printable login fails.
        {"X-Neenmachine-Author": "agent", "tailscale-user-login": "bad\x07login"},
    ]
    for headers in bad_headers:
        assert (
            client.post(
                f"{API}/boards", json={"title": "Should fail"}, headers=headers
            ).status_code
            == 422
        )
        assert (
            client.patch(
                path, json={"title": "Should not rename"}, headers=headers
            ).status_code
            == 422
        )
        extra = {}
        if "X-Neenmachine-Author" in headers:
            pres = client.post(
                f"{path}/presence", json={"status": "working"}, headers=headers
            )
            assert pres.status_code == 201, pres.text
            extra["presence_id"] = pres.json()["presence_id"]
        assert (
            client.post(
                f"{path}/apply",
                json={
                    **apply_batch([rectangle("b")], summary="should not apply"),
                    **extra,
                },
                headers=headers,
            ).status_code
            == 422
        )
        assert (
            client.post(
                f"{path}/operations/{op_id}/undo", json=extra, headers=headers
            ).status_code
            == 422
        )

    assert client.get(f"{API}/boards").json()["total"] == 1
    assert board_row(board_id) == baseline_board
    assert client.get(EVENTS).json()["events"] == baseline_events


def test_worst_case_unicode_metadata_and_defensive_byte_cap_and_db_checks(client):
    # Worst valid board title (200 4-byte emoji = 800 UTF-8 bytes) and summary
    # (500 4-byte emoji = 2000 UTF-8 bytes) commit and round-trip cleanly.
    max_title = "🚀" * 200
    max_summary = "🔥" * 500
    assert len(max_title) == 200 and len(max_title.encode("utf-8")) == 800
    assert len(max_summary) == 500 and len(max_summary.encode("utf-8")) == 2000

    created = client.post(f"{API}/boards", json={"title": max_title})
    assert created.status_code == 201, created.text
    board_id = created.json()["id"]

    applied = client.post(
        f"{API}/boards/{board_id}/apply",
        json=apply_batch([rectangle("e")], summary=max_summary),
    )
    assert applied.status_code == 200, applied.text
    op_id = applied.json()["operation_id"]

    # Undo derives "undo: " + prior summary sliced to 500 chars and validated <= 2000 UTF-8 bytes.
    undone = client.post(f"{API}/boards/{board_id}/operations/{op_id}/undo", json={})
    assert undone.status_code == 200, undone.text

    events = client.get(EVENTS).json()["events"]
    assert events[0]["event_title"] == f"created {max_title}"
    assert events[1]["metadata"]["change_summary"] == max_summary
    assert events[2]["metadata"]["change_summary"] == f"undo: {max_summary}"[:500]
    assert len(events[2]["metadata"]["change_summary"]) == 500
    assert len(events[2]["metadata"]["change_summary"].encode("utf-8")) <= 2000

    # Defensive over-20,480-byte metadata fixture is rejected before insert.
    before_count = len(event_rows())
    oversized = {"blob": "a" * (storage.MAX_ACTIVITY_METADATA_BYTES + 1)}
    with pytest.raises(BoardError) as exc:
        storage._encode_activity_metadata(oversized)
    assert exc.value.status == 422
    assert len(event_rows()) == before_count

    # SQLite storage CHECK backstops reject invalid kind, invalid object_id,
    # over-20,480-byte metadata_json, and (author_name=NULL, author_login!=NULL).
    now = storage._now()
    valid_row = {
        "kind": "board_created",
        "object_id": uuid4().hex,
        "event_title": "created x",
        "author_name": "local",
        "author_login": None,
        "occurred_at": now,
        "metadata_json": '{"object_title":"x","revision":0}',
    }
    invalid_overrides = [
        {"kind": "page_published"},
        {"object_id": "NOT_HEX_32_CHARS_0123456789abcde"},
        {"object_id": "a" * 31},
        {"author_name": None, "author_login": "orphan-login"},
        {"metadata_json": "x" * (storage.MAX_ACTIVITY_METADATA_BYTES + 1)},
    ]
    for override in invalid_overrides:
        with (
            pytest.raises(sqlite3.IntegrityError),
            storage._transaction(write=True) as db,
        ):
            storage._insert(db, "activity_events", {**valid_row, **override})


@pytest.mark.parametrize("stage", ("before_insert", "after_insert"))
@pytest.mark.parametrize(
    "mutation", ("create", "rename", "apply", "undo", "trash", "restore")
)
def test_mutation_and_activity_event_share_one_transaction(
    client, monkeypatch, mutation, stage
):
    actor = Author("alice", "alice@example.test", "human")
    board = collaboration.create("Atomicity", actor)
    board_id = board["id"]
    op_id = None
    if mutation == "undo":
        applied = collaboration.apply(
            board_id, actor, [batch([rectangle("x")])["operations"][0]], "seed x"
        )
        op_id = applied["operation_id"]
    elif mutation == "restore":
        trash.trash(board_id)

    with closing(storage._connection()) as db:
        before_boards = [
            dict(r) for r in db.execute("SELECT * FROM boards ORDER BY id")
        ]
        before_ops = [
            dict(r)
            for r in db.execute("SELECT * FROM board_operations ORDER BY cursor")
        ]
    before_events = event_rows()

    original = storage.append_activity_event

    def failing_append(db, **kwargs):
        if stage == "after_insert":
            original(db, **kwargs)
        raise sqlite3.OperationalError(f"injected {stage} failure for {mutation}")

    monkeypatch.setattr(storage, "append_activity_event", failing_append)

    with pytest.raises(sqlite3.OperationalError, match="injected"):
        if mutation == "create":
            collaboration.create("Should rollback", actor)
        elif mutation == "rename":
            collaboration.rename(board_id, "Should rollback", actor)
        elif mutation == "apply":
            collaboration.apply(
                board_id,
                actor,
                [batch([rectangle("y")])["operations"][0]],
                "should rollback",
            )
        elif mutation == "undo":
            assert op_id is not None
            collaboration.undo(board_id, actor, op_id)
        elif mutation == "trash":
            trash.trash(board_id)
        elif mutation == "restore":
            trash.restore(board_id)

    with closing(storage._connection()) as db:
        after_boards = [dict(r) for r in db.execute("SELECT * FROM boards ORDER BY id")]
        after_ops = [
            dict(r)
            for r in db.execute("SELECT * FROM board_operations ORDER BY cursor")
        ]
    assert after_boards == before_boards
    assert after_ops == before_ops
    assert event_rows() == before_events


def test_feed_pagination_cursor_validation_and_loopback_guards(client):
    for i in range(5):
        resp = client.post(f"{API}/boards", json={"title": f"Board {i}"})
        assert resp.status_code == 201

    # Paginate oldest-first with limit=2 across 5 events.
    p1 = client.get(EVENTS, params={"after": "0", "limit": "2"}).json()
    assert [e["id"] for e in p1["events"]] == [1, 2]
    assert p1["next_after"] == 2 and p1["has_more"] is True

    p2 = client.get(
        EVENTS, params={"after": str(p1["next_after"]), "limit": "2"}
    ).json()
    assert [e["id"] for e in p2["events"]] == [3, 4]
    assert p2["next_after"] == 4 and p2["has_more"] is True

    p3 = client.get(
        EVENTS, params={"after": str(p2["next_after"]), "limit": "2"}
    ).json()
    assert [e["id"] for e in p3["events"]] == [5]
    assert p3["next_after"] == 5 and p3["has_more"] is False

    # Exact boundary: limit equals remaining count -> has_more is False.
    exact = client.get(EVENTS, params={"after": "3", "limit": "2"}).json()
    assert [e["id"] for e in exact["events"]] == [4, 5]
    assert exact["next_after"] == 5 and exact["has_more"] is False

    # Empty tail preserves input after.
    tail = client.get(EVENTS, params={"after": "5", "limit": "2"}).json()
    assert tail == {"events": [], "next_after": 5, "has_more": False}

    # Max signed 64-bit cursor is accepted.
    high = client.get(EVENTS, params={"after": str(MAX_INTEGER)}).json()
    assert high == {"events": [], "next_after": MAX_INTEGER, "has_more": False}

    # Invalid cursors rejected with 400 bad_cursor.
    for bad_after in ("00", "01", "-1", "+1", " 0", "abc", "", str(MAX_INTEGER + 1)):
        resp = client.get(EVENTS, params={"after": bad_after})
        assert resp.status_code == 400, (bad_after, resp.text)
        assert resp.json()["code"] == "bad_cursor"

    # Invalid limits rejected with 422 invalid_request.
    for bad_limit in ("0", "201", "-1", "01", "abc", ""):
        resp = client.get(EVENTS, params={"limit": bad_limit})
        assert resp.status_code == 422, (bad_limit, resp.text)
        assert resp.json()["code"] == "invalid_request"

    # Duplicate query params rejected with 422.
    assert client.get(f"{EVENTS}?after=0&after=1").status_code == 422
    assert client.get(f"{EVENTS}?limit=1&limit=2").status_code == 422

    # Unknown and invalid context event ids return 404.
    for bad_id in ("0", "01", "-1", "abc", str(MAX_INTEGER + 1), "999999"):
        resp = client.get(f"{EVENTS}/{bad_id}/context")
        assert resp.status_code == 404, (bad_id, resp.text)
        assert resp.json()["code"] == "event_not_found"

    # Loopback-only: X-Forwarded-Host rejected with 404 on both feed and context.
    forwarded = {"X-Forwarded-Host": "machine.tailnet.ts.net"}
    assert client.get(EVENTS, headers=forwarded).status_code == 404
    assert (
        client.get(f"{EVENTS}?after=bad&limit=bad", headers=forwarded).status_code
        == 404
    )
    assert client.get(f"{EVENTS}/1/context", headers=forwarded).status_code == 404
