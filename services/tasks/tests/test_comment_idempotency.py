"""Backend idempotency tests for POST /tasks/api/tickets/{key}/comments (NM-89)."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from nm_svc_tasks import storage
from nm_svc_tasks.app import app
from nm_svc_tasks.model import Author

API = "/tasks/api"
PROJECT = f"{API}/projects/NM"
TICKETS = f"{API}/tickets"
TICKET = f"{TICKETS}/NM-1"
EVENTS = f"{API}/events"
CHANGES = f"{API}/changes"


@pytest.fixture
def database(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("NM_ALLOWED_LOGINS", raising=False)
    return tmp_path / "tasks" / "tasks.db"


@pytest.fixture
def client(database):
    with TestClient(app) as client:
        yield client


def result(response, status=200):
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "no-store"
    if status == 204:
        return None
    return response.json()


def seed_ticket(client, *, key="NM", title="Ship comments"):
    result(client.post(f"{API}/projects", json={"key": key, "name": "Machine"}), 201)
    return result(
        client.post(f"{API}/projects/{key}/tickets", json={"title": title}), 201
    )


def test_comment_idempotency_first_create_and_replay_returns_existing(client, database):
    seed_ticket(client)
    key = uuid4().hex
    headers = {
        "Idempotency-Key": key,
        "tailscale-user-login": "operator@example.org",
    }

    first = result(
        client.post(f"{TICKET}/comments", json={"body": "same body"}, headers=headers),
        201,
    )
    assert first["ticket_version"] == 2
    assert first["comment"]["body"] == "same body"
    assert first["comment"]["author"] == {
        "name": "operator@example.org",
        "login": "operator@example.org",
    }
    events_before = result(client.get(EVENTS))["events"]
    changes_before = result(client.get(CHANGES, params={"after": 0}))["items"]

    # Another author posts identical text, advancing ticket version to 3.
    other = result(
        client.post(
            f"{TICKET}/comments",
            json={"body": "same body"},
            headers={"tailscale-user-login": "other@example.org"},
        ),
        201,
    )
    assert other["comment"]["id"] != first["comment"]["id"]
    assert other["ticket_version"] == 3
    events_after_other = result(client.get(EVENTS))["events"]
    changes_after_other = result(client.get(CHANGES, params={"after": 0}))["items"]

    # Replay with the same Idempotency-Key (even across a fresh app/DB lifecycle)
    # returns the exact original comment and ticket_version with zero duplicate writes.
    with TestClient(app) as reopened:
        replayed = result(
            reopened.post(
                f"{TICKET}/comments", json={"body": "same body"}, headers=headers
            ),
            201,
        )
    assert replayed == first
    assert result(client.get(f"{TICKET}/comments"))["total"] == 2
    assert result(client.get(TICKET))["version"] == 3
    assert len(result(client.get(EVENTS))["events"]) == len(events_after_other)
    assert len(events_after_other) == len(events_before) + 1
    assert len(result(client.get(CHANGES, params={"after": 0}))["items"]) == len(
        changes_after_other
    )
    assert len(changes_after_other) == len(changes_before) + 2


def test_comment_idempotency_conflict_same_key_different_body(client):
    seed_ticket(client)
    secret_key = "secret-key-canary-1234567890"
    headers = {"Idempotency-Key": secret_key}

    first = result(
        client.post(
            f"{TICKET}/comments", json={"body": "original-secret-text"}, headers=headers
        ),
        201,
    )
    events_before = result(client.get(EVENTS))["events"]
    changes_before = result(client.get(CHANGES, params={"after": 0}))["items"]

    for conflicting_body in ("different-secret-text", "original-secret-text "):
        conflict = result(
            client.post(
                f"{TICKET}/comments",
                json={"body": conflicting_body},
                headers=headers,
            ),
            409,
        )
        assert conflict["code"] == "idempotency_conflict"
        assert conflict["current"] is None
        assert secret_key not in conflict["detail"]
        assert "original-secret-text" not in conflict["detail"]
        assert conflicting_body not in conflict["detail"]

    assert result(client.get(f"{TICKET}/comments"))["items"] == [first["comment"]]
    assert result(client.get(TICKET))["version"] == 2
    assert result(client.get(EVENTS))["events"] == events_before
    assert result(client.get(CHANGES, params={"after": 0}))["items"] == changes_before


def test_comment_idempotency_author_and_ticket_isolation(client):
    seed_ticket(client)
    second_ticket = result(
        client.post(f"{PROJECT}/tickets", json={"title": "Second"}), 201
    )
    shared_key = uuid4().hex

    alice = result(
        client.post(
            f"{TICKET}/comments",
            json={"body": "shared text"},
            headers={
                "Idempotency-Key": shared_key,
                "tailscale-user-login": "alice@example.org",
            },
        ),
        201,
    )
    # Different login with the same key and same body does NOT collapse.
    bob = result(
        client.post(
            f"{TICKET}/comments",
            json={"body": "shared text"},
            headers={
                "Idempotency-Key": shared_key,
                "tailscale-user-login": "bob@example.org",
            },
        ),
        201,
    )
    # Same login, different claimed author name does NOT collapse or conflict.
    agent_a = result(
        client.post(
            f"{TICKET}/comments",
            json={"body": "agent a body"},
            headers={
                "Idempotency-Key": shared_key,
                "tailscale-user-login": "alice@example.org",
                "X-Neenmachine-Author": "agent-a",
            },
        ),
        201,
    )
    # Same claimed author name, local (no login) vs tailnet login does NOT collapse.
    local_agent_a = result(
        client.post(
            f"{TICKET}/comments",
            json={"body": "local agent a body"},
            headers={
                "Idempotency-Key": shared_key,
                "X-Neenmachine-Author": "agent-a",
            },
        ),
        201,
    )
    # Same author and same key on another ticket does NOT collapse or conflict.
    other_ticket_comment = result(
        client.post(
            f"{TICKETS}/{second_ticket['key']}/comments",
            json={"body": "other ticket body"},
            headers={
                "Idempotency-Key": shared_key,
                "tailscale-user-login": "alice@example.org",
            },
        ),
        201,
    )

    ids = {
        alice["comment"]["id"],
        bob["comment"]["id"],
        agent_a["comment"]["id"],
        local_agent_a["comment"]["id"],
        other_ticket_comment["comment"]["id"],
    }
    assert len(ids) == 5
    assert result(client.get(f"{TICKET}/comments"))["total"] == 4
    assert (
        result(client.get(f"{TICKETS}/{second_ticket['key']}/comments"))["total"] == 1
    )

    # Without Idempotency-Key, identical bodies by the same author still create distinct comments.
    no_key_1 = result(client.post(f"{TICKET}/comments", json={"body": "unkeyed"}), 201)
    no_key_2 = result(client.post(f"{TICKET}/comments", json={"body": "unkeyed"}), 201)
    assert no_key_1["comment"]["id"] != no_key_2["comment"]["id"]


def test_comment_idempotency_header_validation_does_zero_writes(client):
    seed_ticket(client)
    valid = uuid4().hex
    other = uuid4().hex
    invalid_cases = [
        [("Idempotency-Key", "")],
        [("Idempotency-Key", "   ")],
        [("Idempotency-Key", f" {valid}")],
        [("Idempotency-Key", f"{valid} ")],
        [("Idempotency-Key", "abc def")],
        [("Idempotency-Key", f"{valid},{valid}")],
        [("Idempotency-Key", valid), ("Idempotency-Key", valid)],
        [("Idempotency-Key", valid), ("idempotency-key", other)],
        [("Idempotency-Key", "bad/slash")],
        [("Idempotency-Key", "../traversal")],
        [("Idempotency-Key", "<script>")],
        [("Idempotency-Key", "a" * 129)],
    ]

    for headers in invalid_cases:
        error = result(
            client.post(f"{TICKET}/comments", json={"body": "nope"}, headers=headers),
            422,
        )
        assert error["code"] == "invalid_request"
        for _, raw in headers:
            if len(raw) >= 4:
                assert raw not in error["detail"]

    assert result(client.get(f"{TICKET}/comments"))["total"] == 0
    assert result(client.get(TICKET))["version"] == 1

    # Valid boundary keys succeed.
    for key in ("a", "a" * 128, str(uuid4()), valid, "Key_1-A"):
        created = result(
            client.post(
                f"{TICKET}/comments",
                json={"body": f"ok {key[:8]}"},
                headers={"Idempotency-Key": key},
            ),
            201,
        )
        assert created["comment"]["id"]


def test_comment_idempotency_concurrent_duplicate_requests(client):
    seed_ticket(client)
    key = uuid4().hex
    workers = 8
    barrier = Barrier(workers, timeout=5)

    def send_same(_):
        barrier.wait()
        return storage.add_comment("NM-1", "concurrent body", Author("local"), key)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(send_same, range(workers)))

    assert all(item == results[0] for item in results)
    assert result(client.get(f"{TICKET}/comments"))["total"] == 1
    assert result(client.get(TICKET))["version"] == 2
    comment_events = [
        e
        for e in result(client.get(EVENTS))["events"]
        if e["kind"] == "ticket_commented"
    ]
    assert len(comment_events) == 1

    # Concurrent conflicting bodies on the same key: one wins, the other gets typed 409.
    conflict_key = uuid4().hex
    mix_barrier = Barrier(6, timeout=5)

    def send_mixed(index):
        body = "body-a" if index % 2 == 0 else "body-b"
        mix_barrier.wait()
        try:
            return (
                "ok",
                body,
                storage.add_comment("NM-1", body, Author("local"), conflict_key),
            )
        except storage.TaskError as exc:
            return ("err", body, exc.status, exc.body["code"])

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(send_mixed, range(6)))

    oks = [item for item in outcomes if item[0] == "ok"]
    errs = [item for item in outcomes if item[0] == "err"]
    assert len(oks) == 3 and len(errs) == 3
    winning_body = oks[0][1]
    assert all(item[1] == winning_body and item[2] == oks[0][2] for item in oks)
    assert all(
        item[1] != winning_body and item[2:] == (409, "idempotency_conflict")
        for item in errs
    )
    assert result(client.get(f"{TICKET}/comments"))["total"] == 2

    # Concurrent duplicate HTTP requests with the same Idempotency-Key also collapse to one comment.
    http_key = uuid4().hex
    http_barrier = Barrier(4, timeout=5)

    def send_http(_):
        http_client = TestClient(app)
        http_barrier.wait()
        resp = http_client.post(
            f"{TICKET}/comments",
            json={"body": "http concurrent body"},
            headers={"Idempotency-Key": http_key},
        )
        return resp.status_code, resp.json()

    with ThreadPoolExecutor(max_workers=4) as pool:
        http_results = list(pool.map(send_http, range(4)))

    assert all(
        status == 201 and body == http_results[0][1] for status, body in http_results
    )
    assert result(client.get(f"{TICKET}/comments"))["total"] == 3


def test_comment_idempotency_atomic_rollback_and_trash_purge_lifecycle(
    client, database
):
    seed_ticket(client)
    key = uuid4().hex

    # Failed transaction rolls back comment_idempotency together with comments.
    with closing(sqlite3.connect(database)) as db:
        db.execute(
            "CREATE TRIGGER break_outbox BEFORE INSERT ON events "
            "BEGIN SELECT RAISE(ABORT, 'outbox failed'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="outbox failed"):
        storage.add_comment("NM-1", "rolled back", Author("local"), key)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT count(*) FROM comments").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM comment_idempotency").fetchone() == (0,)
        db.execute("DROP TRIGGER break_outbox")

    # Retry with the exact same key succeeds after rollback.
    created = result(
        client.post(
            f"{TICKET}/comments",
            json={"body": "rolled back"},
            headers={"Idempotency-Key": key},
        ),
        201,
    )

    # Trashed ticket rejects replay with 404, restore preserves idempotency, purge cascades.
    batch = result(client.delete(TICKET, params={"version": created["ticket_version"]}))
    assert (
        result(
            client.post(
                f"{TICKET}/comments",
                json={"body": "rolled back"},
                headers={"Idempotency-Key": key},
            ),
            404,
        )["code"]
        == "ticket_not_found"
    )
    result(client.post(f"{API}/trash/{batch['id']}/restore"))
    replayed = result(
        client.post(
            f"{TICKET}/comments",
            json={"body": "rolled back"},
            headers={"Idempotency-Key": key},
        ),
        201,
    )
    assert replayed == created
    assert result(client.get(f"{TICKET}/comments"))["total"] == 1

    batch2 = result(
        client.delete(TICKET, params={"version": created["ticket_version"]})
    )
    result(client.delete(f"{API}/trash/{batch2['id']}"), 204)
    with closing(sqlite3.connect(database)) as db:
        db.execute("PRAGMA foreign_keys = ON")
        assert db.execute("SELECT count(*) FROM comments").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM comment_idempotency").fetchone() == (0,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_comment_idempotency_over_500_comments_and_same_text_by_others(
    client, database
):
    ticket = seed_ticket(client)
    # Seed 505 existing comments including identical text by other authors.
    with closing(sqlite3.connect(database)) as db, db:
        rows = [
            (
                f"{i:032x}",
                ticket["id"],
                "duplicate text" if i % 50 == 0 else f"comment {i}",
                f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}.000000Z",
                "other@example.org",
                "other@example.org",
            )
            for i in range(1, 506)
        ]
        db.executemany(
            "INSERT INTO comments(id, ticket_id, body, created_at, author, author_login) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )

    key = uuid4().hex
    author_a = {
        "Idempotency-Key": key,
        "tailscale-user-login": "author-a@example.org",
    }
    first = result(
        client.post(
            f"{TICKET}/comments", json={"body": "duplicate text"}, headers=author_a
        ),
        201,
    )
    # Another user posts the exact same text afterwards.
    other = result(
        client.post(
            f"{TICKET}/comments",
            json={"body": "duplicate text"},
            headers={"tailscale-user-login": "author-b@example.org"},
        ),
        201,
    )
    assert other["comment"]["id"] != first["comment"]["id"]

    # Author A's replay returns its exact comment (#506) even past 500 comments.
    replayed = result(
        client.post(
            f"{TICKET}/comments", json={"body": "duplicate text"}, headers=author_a
        ),
        201,
    )
    assert replayed == first
    assert result(client.get(f"{TICKET}/comments", params={"limit": 1}))["total"] == 507


def test_comment_idempotency_additive_migration_and_rollback_cascade(database):
    storage.initialize()
    storage.initialize()
    with closing(sqlite3.connect(database)) as db:
        tables = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")
        }
        assert "comment_idempotency" in tables
        # Verify existing comments table columns were NOT altered.
        comment_cols = [row[1] for row in db.execute("PRAGMA table_info(comments)")]
        assert comment_cols == [
            "id",
            "ticket_id",
            "body",
            "created_at",
            "author",
            "author_login",
        ]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []

    # Simulate rollback: older code unaware of comment_idempotency deletes a ticket under foreign_keys=ON.
    with TestClient(app) as client:
        ticket = seed_ticket(client)
        result(
            client.post(
                f"{TICKET}/comments",
                json={"body": "created before rollback"},
                headers={"Idempotency-Key": uuid4().hex},
            ),
            201,
        )
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        assert db.execute("SELECT count(*) FROM comment_idempotency").fetchone() == (1,)
        db.execute("DELETE FROM tickets WHERE id = ?", (ticket["id"],))
        assert db.execute("SELECT count(*) FROM comments").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM comment_idempotency").fetchone() == (0,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
