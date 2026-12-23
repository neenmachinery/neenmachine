"""Focused tests for NM-289 slice 1 timeline schema, read models, pagination, and permalink."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from nm_core import runs
from nm_core.config import log_dir
from nm_core.db import DatabaseBusy, connect
from nm_svc_timeline import storage
from nm_svc_timeline.app import app
from nm_svc_timeline.model import (
    DEFAULT_EVENT_LIMIT,
    MAX_EVENT_LIMIT,
    MAX_INTEGER,
    MAX_PROFILES,
    MAX_REPLIES,
    SchemaError,
    encode_post_cursor,
)

BASE_TIME = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)


def _stamp(offset_seconds: int = 0) -> str:
    return (
        (BASE_TIME + timedelta(seconds=offset_seconds))
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def _hex32(seed: int) -> str:
    return f"{seed:032x}"


def _seed_profile(
    db: sqlite3.Connection,
    handle: str,
    *,
    display_name: str | None = None,
    bio: str = "",
    avatar_artifact_id: str | None = None,
    version: int = 1,
    offset_seconds: int = 0,
    created_by: str = "operator",
    created_login: str | None = "operator@example.invalid",
) -> str:
    now = _stamp(offset_seconds)
    db.execute(
        """INSERT INTO profiles (
             handle, display_name, bio, avatar_artifact_id, version,
             created_at, updated_at, created_by, created_login, updated_by, updated_login
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            handle,
            display_name or handle.replace("_", " ").title(),
            bio,
            avatar_artifact_id,
            version,
            now,
            now,
            created_by,
            created_login,
            created_by,
            created_login,
        ),
    )
    return handle


def _seed_post(
    db: sqlite3.Connection,
    profile_handle: str,
    body: str,
    *,
    post_id: str | None = None,
    reply_to_id: str | None = None,
    links: list[str] = (),
    media: list[tuple[str, str]] = (),
    offset_seconds: int = 0,
    created_by: str = "agent_runner",
    created_login: str | None = "operator@example.invalid",
) -> str:
    pid = post_id or uuid4().hex
    now = _stamp(offset_seconds)
    db.execute(
        """INSERT INTO posts (
             id, profile_handle, body, reply_to_id, created_at, created_by, created_login
           ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (pid, profile_handle, body, reply_to_id, now, created_by, created_login),
    )
    for position, url in enumerate(links):
        db.execute(
            "INSERT INTO post_links (post_id, position, url) VALUES (?, ?, ?)",
            (pid, position, url),
        )
    for position, (artifact_id, alt_text) in enumerate(media):
        db.execute(
            "INSERT INTO post_media (post_id, position, artifact_id, alt_text) "
            "VALUES (?, ?, ?, ?)",
            (pid, position, artifact_id, alt_text),
        )
    return pid


def test_initialize_creates_exact_v1_schema_and_is_idempotent():
    with TestClient(app) as client:
        response = client.get("/timeline/healthz")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
        assert response.headers["cache-control"] == "no-store"

    with closing(connect("timeline")) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert storage._schema(db) == storage._expected_v1_schema()

        tables = {
            row["name"]
            for row in db.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*'"
            )
            if row["name"] not in runs.SCHEMA_OBJECTS
        }
        assert tables == {
            "profiles",
            "posts",
            "post_links",
            "post_media",
            "activity_events",
        }
        indexes = {
            row["name"]
            for row in db.execute(
                "SELECT name FROM sqlite_schema WHERE type='index' AND name NOT GLOB 'sqlite_*'"
            )
            if row["name"] not in runs.SCHEMA_OBJECTS
        }
        assert indexes == {
            "posts_seq_desc",
            "posts_profile_seq_desc",
            "posts_reply_to_seq_asc",
        }
        assert db.execute("SELECT count(1) FROM activity_events").fetchone()[0] == 0

    # Second startup against the initialized DB (including scheduler run tables) stays healthy.
    with TestClient(app) as client:
        assert client.get("/timeline/healthz").status_code == 200


@pytest.mark.parametrize(
    "setup_sql",
    [
        "CREATE TABLE profiles (handle TEXT PRIMARY KEY)",
        "DROP TABLE activity_events",
        "DROP INDEX posts_reply_to_seq_asc",
        "CREATE TABLE mystery (id TEXT PRIMARY KEY)",
        "ALTER TABLE posts ADD COLUMN unexpected TEXT",
        "CREATE TRIGGER extra_trig AFTER INSERT ON posts BEGIN SELECT 1; END",
    ],
    ids=[
        "partial_profiles_only",
        "missing_activity_events",
        "missing_reply_index",
        "extra_unknown_table",
        "extra_column",
        "extra_trigger",
    ],
)
def test_initialize_refuses_unknown_or_partial_schema_without_modifying_db(setup_sql):
    if setup_sql.startswith("CREATE TABLE profiles"):
        with closing(connect("timeline")) as db:
            db.execute(setup_sql)
            db.commit()
    else:
        storage.initialize()
        with closing(connect("timeline")) as db:
            db.execute(setup_sql)
            db.commit()

    with closing(connect("timeline")) as observer:
        before_schema = storage._schema(observer)
        before_version = observer.execute("PRAGMA data_version").fetchone()[0]

        with (
            pytest.raises(
                SchemaError, match="unrecognized timeline database schema"
            ) as exc,
            TestClient(app),
        ):
            pytest.fail("lifespan must not yield with unrecognized schema")
        assert exc.value.status == 503
        assert exc.value.body == {
            "code": "timeline_schema_error",
            "detail": "unrecognized timeline database schema.",
        }
        assert observer.execute("PRAGMA data_version").fetchone()[0] == before_version
        assert storage._schema(observer) == before_schema


def test_initialize_refuses_foreign_key_violation():
    storage.initialize()
    with closing(connect("timeline")) as db:
        db.execute("PRAGMA foreign_keys = OFF")
        db.execute(
            "INSERT INTO posts (id, profile_handle, body, reply_to_id, created_at, created_by) "
            "VALUES (?, ?, ?, NULL, ?, ?)",
            (_hex32(1), "ghost_profile", "orphan", _stamp(), "seed"),
        )
        db.commit()

    with pytest.raises(SchemaError, match="foreign key check") as exc:
        storage.initialize()
    assert exc.value.status == 503


def test_profiles_list_and_detail_shape_order_and_login_nondisclosure():
    storage.initialize()
    avatar_id = _hex32(42)
    with storage._transaction(write=True) as db:
        _seed_profile(
            db,
            "zeta_ops",
            display_name="Zeta Ops",
            bio="build updates",
            avatar_artifact_id=avatar_id,
            version=3,
            offset_seconds=10,
            created_by="operator@example.invalid",
            created_login="operator@example.invalid",
        )
        _seed_profile(
            db,
            "alpha_bot",
            display_name="Alpha Bot",
            bio="",
            avatar_artifact_id=None,
            version=1,
            offset_seconds=20,
            created_by="runner",
            created_login="hidden-login@example.invalid",
        )

    with TestClient(app) as client:
        listed = client.get("/timeline/api/profiles")
        assert listed.status_code == 200
        assert listed.headers["cache-control"] == "no-store"
        body = listed.json()
        assert [p["handle"] for p in body["profiles"]] == ["alpha_bot", "zeta_ops"]
        assert body["profiles"][0] == {
            "handle": "alpha_bot",
            "display_name": "Alpha Bot",
            "bio": "",
            "avatar_artifact_id": None,
            "avatar_url": None,
            "version": 1,
            "created_at": _stamp(20),
            "updated_at": _stamp(20),
        }
        assert body["profiles"][1] == {
            "handle": "zeta_ops",
            "display_name": "Zeta Ops",
            "bio": "build updates",
            "avatar_artifact_id": avatar_id,
            "avatar_url": f"/artifacts/api/files/{avatar_id}/raw",
            "version": 3,
            "created_at": _stamp(10),
            "updated_at": _stamp(10),
        }
        assert "example.invalid" not in listed.text

        one = client.get("/timeline/api/profiles/zeta_ops")
        assert one.status_code == 200
        assert one.headers["cache-control"] == "no-store"
        assert one.json() == body["profiles"][1]

        missing = client.get("/timeline/api/profiles/unknown_agent")
        assert missing.status_code == 404
        assert missing.json()["code"] == "profile_not_found"
        assert missing.headers["cache-control"] == "no-store"

        for bad_handle in ("UPPER", "bad-dash", "a" * 31, "bad!handle"):
            bad = client.get(f"/timeline/api/profiles/{bad_handle}")
            assert bad.status_code == 422
            assert bad.json()["code"] == "invalid_handle"
            assert bad_handle not in bad.json()["detail"]
            assert bad.headers["cache-control"] == "no-store"


def test_profiles_list_is_bounded_at_200():
    storage.initialize()
    with storage._transaction(write=True) as db:
        for index in range(MAX_PROFILES + 5):
            _seed_profile(db, f"agent_{index:03d}", offset_seconds=index)

    with TestClient(app) as client:
        response = client.get("/timeline/api/profiles")
        assert response.status_code == 200
        profiles = response.json()["profiles"]
        assert len(profiles) == MAX_PROFILES
        assert profiles[0]["handle"] == "agent_000"
        assert profiles[-1]["handle"] == f"agent_{MAX_PROFILES - 1:03d}"


def test_combined_and_profile_pagination_order_shape_and_bounds():
    storage.initialize()
    avatar_id = _hex32(100)
    media_1 = _hex32(201)
    media_2 = _hex32(202)
    with storage._transaction(write=True) as db:
        _seed_profile(db, "alpha", display_name="Alpha", avatar_artifact_id=avatar_id)
        _seed_profile(db, "beta", display_name="Beta")
        p1 = _seed_post(db, "alpha", "first update", offset_seconds=1)
        p2 = _seed_post(
            db,
            "beta",
            "second update",
            links=["https://example.invalid/1", "http://example.invalid/2"],
            media=[(media_1, "chart one"), (media_2, "chart two")],
            offset_seconds=2,
        )
        p3 = _seed_post(db, "alpha", "third update", reply_to_id=p1, offset_seconds=3)
        p4 = _seed_post(db, "beta", "fourth update", offset_seconds=4)
        p5 = _seed_post(db, "alpha", "fifth update", offset_seconds=5)

    with TestClient(app) as client:
        seen_ids: list[str] = []
        cursor: str | None = None
        pages: list[dict] = []
        while True:
            params: dict[str, object] = {"limit": 2}
            if cursor is not None:
                params["before"] = cursor
            resp = client.get("/timeline/api/posts", params=params)
            assert resp.status_code == 200
            assert resp.headers["cache-control"] == "no-store"
            payload = resp.json()
            pages.append(payload)
            seen_ids.extend(post["id"] for post in payload["posts"])
            cursor = payload["next_cursor"]
            if cursor is None:
                break

        assert seen_ids == [p5, p4, p3, p2, p1]
        assert len(pages) == 3
        assert len(pages[0]["posts"]) == 2
        assert len(pages[1]["posts"]) == 2
        assert len(pages[2]["posts"]) == 1

        # Verify exact public post shape (links, media raw_url, reply summary, no seq/login).
        by_id = {post["id"]: post for page in pages for post in page["posts"]}
        assert by_id[p2] == {
            "id": p2,
            "profile": {
                "handle": "beta",
                "display_name": "Beta",
                "avatar_artifact_id": None,
                "avatar_url": None,
            },
            "body": "second update",
            "links": ["https://example.invalid/1", "http://example.invalid/2"],
            "media": [
                {
                    "artifact_id": media_1,
                    "alt": "chart one",
                    "raw_url": f"/artifacts/api/files/{media_1}/raw",
                },
                {
                    "artifact_id": media_2,
                    "alt": "chart two",
                    "raw_url": f"/artifacts/api/files/{media_2}/raw",
                },
            ],
            "reply_to": None,
            "created_at": _stamp(2),
        }
        assert by_id[p3]["reply_to"] == {
            "id": p1,
            "profile": {
                "handle": "alpha",
                "display_name": "Alpha",
                "avatar_artifact_id": avatar_id,
                "avatar_url": f"/artifacts/api/files/{avatar_id}/raw",
            },
            "body": "first update",
            "created_at": _stamp(1),
        }
        assert "seq" not in by_id[p3]
        assert "created_by" not in by_id[p3]
        assert "created_login" not in by_id[p3]

        # Profile-filtered pagination.
        page_1 = client.get(
            "/timeline/api/posts", params={"profile": "alpha", "limit": 2}
        )
        assert page_1.status_code == 200
        assert [p["id"] for p in page_1.json()["posts"]] == [p5, p3]
        assert page_1.json()["next_cursor"] is not None

        page_2 = client.get(
            "/timeline/api/posts",
            params={
                "profile": "alpha",
                "limit": 2,
                "before": page_1.json()["next_cursor"],
            },
        )
        assert page_2.status_code == 200
        assert [p["id"] for p in page_2.json()["posts"]] == [p1]
        assert page_2.json()["next_cursor"] is None

        # Bounds and error responses.
        assert (
            client.get("/timeline/api/posts", params={"profile": "ghost"}).status_code
            == 404
        )
        for bad_params in (
            {"limit": 0},
            {"limit": 51},
            {"limit": -1},
            {"limit": "abc"},
            {"profile": ""},
            {"profile": "BAD_HANDLE"},
            {"before": ""},
            {"before": "5"},
            {"before": p1},
            {"before": f"{encode_post_cursor(3)}="},
            {"before": "not!a!cursor"},
        ):
            bad = client.get("/timeline/api/posts", params=bad_params)
            assert bad.status_code == 422, f"expected 422 for {bad_params}"
            assert bad.headers["cache-control"] == "no-store"


def test_concurrent_inserts_ahead_of_cursor_cause_no_duplicates_or_gaps():
    storage.initialize()
    with storage._transaction(write=True) as db:
        _seed_profile(db, "alpha")
        _seed_profile(db, "beta")
        initial = [
            _seed_post(
                db,
                "alpha" if i % 2 == 1 else "beta",
                f"post {i}",
                offset_seconds=i,
            )
            for i in range(1, 6)
        ]

    with TestClient(app) as client:
        first_page = client.get("/timeline/api/posts", params={"limit": 2})
        assert first_page.status_code == 200
        first_ids = [p["id"] for p in first_page.json()["posts"]]
        cursor = first_page.json()["next_cursor"]
        assert first_ids == [initial[4], initial[3]]
        assert cursor is not None

        # Simulate concurrent newer posts arriving ahead of the existing cursor.
        with storage._transaction(write=True) as db:
            newer = [
                _seed_post(db, "alpha", f"new post {i}", offset_seconds=10 + i)
                for i in range(1, 4)
            ]

        walked = list(first_ids)
        while cursor is not None:
            resp = client.get(
                "/timeline/api/posts", params={"limit": 2, "before": cursor}
            )
            assert resp.status_code == 200
            walked.extend(p["id"] for p in resp.json()["posts"])
            cursor = resp.json()["next_cursor"]

        # The cursor walk covers every pre-cursor row once, with zero duplicates or gaps.
        assert walked == list(reversed(initial))
        # A fresh head read sees the newly inserted posts at the front.
        head = client.get("/timeline/api/posts", params={"limit": 3})
        assert [p["id"] for p in head.json()["posts"]] == list(reversed(newer))


def test_post_permalink_returns_parent_and_direct_replies_only():
    storage.initialize()
    parent_media = _hex32(301)
    with storage._transaction(write=True) as db:
        _seed_profile(db, "alpha")
        _seed_profile(db, "beta")
        grandparent = _seed_post(db, "alpha", "grandparent", offset_seconds=1)
        parent = _seed_post(
            db,
            "beta",
            "parent",
            reply_to_id=grandparent,
            links=["https://example.invalid/parent"],
            media=[(parent_media, "parent image")],
            offset_seconds=2,
        )
        target = _seed_post(db, "alpha", "target", reply_to_id=parent, offset_seconds=3)
        reply_1 = _seed_post(
            db, "beta", "first reply", reply_to_id=target, offset_seconds=4
        )
        reply_2 = _seed_post(
            db, "alpha", "second reply", reply_to_id=target, offset_seconds=5
        )
        # Nested grandchild reply must not appear in direct replies of target.
        _seed_post(db, "beta", "nested reply", reply_to_id=reply_1, offset_seconds=6)

    with TestClient(app) as client:
        resp = client.get(f"/timeline/api/posts/{target}")
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-store"
        detail = resp.json()
        assert detail["post"]["id"] == target
        assert detail["post"]["reply_to"]["id"] == parent
        assert detail["parent"]["id"] == parent
        assert detail["parent"]["links"] == ["https://example.invalid/parent"]
        assert detail["parent"]["media"] == [
            {
                "artifact_id": parent_media,
                "alt": "parent image",
                "raw_url": f"/artifacts/api/files/{parent_media}/raw",
            }
        ]
        assert detail["parent"]["reply_to"]["id"] == grandparent
        assert [r["id"] for r in detail["replies"]] == [reply_1, reply_2]
        assert detail["reply_count"] == 2

        root_resp = client.get(f"/timeline/api/posts/{grandparent}")
        assert root_resp.status_code == 200
        root_detail = root_resp.json()
        assert root_detail["parent"] is None
        assert [r["id"] for r in root_detail["replies"]] == [parent]
        assert root_detail["reply_count"] == 1

        missing = client.get(f"/timeline/api/posts/{_hex32(999)}")
        assert missing.status_code == 404
        assert missing.json()["code"] == "post_not_found"

        for bad_id in ("not-hex", _hex32(0xABCDEF).upper(), "a" * 31, "a" * 33):
            bad = client.get(f"/timeline/api/posts/{bad_id}")
            assert bad.status_code == 422
            assert bad.json()["code"] == "invalid_post_id"
            assert bad_id not in bad.json()["detail"]


def test_post_permalink_bounds_direct_replies_at_100_with_exact_count():
    storage.initialize()
    with storage._transaction(write=True) as db:
        _seed_profile(db, "alpha")
        root = _seed_post(db, "alpha", "root post", offset_seconds=0)
        reply_ids = [
            _seed_post(
                db, "alpha", f"reply {i}", reply_to_id=root, offset_seconds=i + 1
            )
            for i in range(MAX_REPLIES + 5)
        ]

    with TestClient(app) as client:
        resp = client.get(f"/timeline/api/posts/{root}")
        assert resp.status_code == 200
        detail = resp.json()
        assert len(detail["replies"]) == MAX_REPLIES
        assert detail["reply_count"] == MAX_REPLIES + 5
        assert [r["id"] for r in detail["replies"]] == reply_ids[:MAX_REPLIES]


def test_guard_read_only_surface_and_database_busy(monkeypatch):
    with TestClient(app) as client:
        # Cross-origin mutation rejected by RequestGuard with no-store.
        blocked = client.post(
            "/timeline/api/posts",
            headers={"Origin": "https://evil.example", "Host": "testserver"},
        )
        assert blocked.status_code == 403
        assert blocked.headers["cache-control"] == "no-store"

        # Slice 5 activates the producer outbox feed with no-store.
        events_resp = client.get("/timeline/api/events")
        assert events_resp.status_code == 200
        assert events_resp.headers["cache-control"] == "no-store"
        assert events_resp.json() == {"events": [], "next_after": 0, "has_more": False}

        def busy(*_args, **_kwargs):
            raise DatabaseBusy("database is busy; retry shortly.")

        monkeypatch.setattr(storage, "list_profiles", busy)
        resp = client.get("/timeline/api/profiles")
        assert resp.status_code == 503
        assert resp.headers["retry-after"] == "1"
        assert resp.headers["cache-control"] == "no-store"
        assert resp.json()["code"] == "database_busy"

        monkeypatch.setattr(storage, "list_activity_events", busy)
        events_busy = client.get("/timeline/api/events")
        assert events_busy.status_code == 503
        assert events_busy.headers["retry-after"] == "1"
        assert events_busy.headers["cache-control"] == "no-store"
        assert events_busy.json()["code"] == "database_busy"


def test_unexpected_read_error_does_not_log_record_content():
    canary = "canary9f4c2a1b.invalid"
    malformed_url = f"ftp://{canary}/p"
    storage.initialize()
    with storage._transaction(write=True) as db:
        _seed_profile(db, "alpha")
        _seed_post(
            db,
            "alpha",
            "post with malformed stored link",
            links=[malformed_url],
            offset_seconds=1,
        )

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/timeline/api/posts")

    assert resp.status_code == 500
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json() == {
        "code": "internal_error",
        "detail": "timeline could not complete the request.",
    }

    log_text = (log_dir() / "timeline.log").read_text(encoding="utf-8")
    assert "unexpected timeline request failure" in log_text
    assert canary not in log_text
    assert "Traceback" not in log_text


def test_profile_create_update_cas_and_immutable_handle():
    avatar_1 = _hex32(10)
    avatar_2 = _hex32(20)
    with TestClient(app) as client:
        # Absent profile refuses expected_version without creating a row.
        bad_absent = client.put(
            "/timeline/api/profiles/alpha_ops",
            json={"display_name": "Alpha Ops", "expected_version": 1},
        )
        assert bad_absent.status_code == 409
        assert bad_absent.headers["cache-control"] == "no-store"
        assert bad_absent.json()["code"] == "stale_update"
        assert "current" not in bad_absent.json()
        assert client.get("/timeline/api/profiles/alpha_ops").status_code == 404

        # Create absent profile with normalized text and avatar artifact id.
        created = client.put(
            "/timeline/api/profiles/alpha_ops",
            json={
                "display_name": "  Alpha Ops  ",
                "bio": "  line 1\r\nline 2\tinfo  ",
                "avatar_artifact_id": avatar_1,
            },
            headers={
                "X-Neenmachine-Author": "operator_cli",
                "Tailscale-User-Login": "secret-login@example.invalid",
            },
        )
        assert created.status_code == 201
        assert created.headers["cache-control"] == "no-store"
        v1 = created.json()
        assert v1["handle"] == "alpha_ops"
        assert v1["display_name"] == "Alpha Ops"
        assert v1["bio"] == "line 1\nline 2\tinfo"
        assert v1["avatar_artifact_id"] == avatar_1
        assert v1["avatar_url"] == f"/artifacts/api/files/{avatar_1}/raw"
        assert v1["version"] == 1
        assert v1["created_at"] == v1["updated_at"]
        assert "secret-login@example.invalid" not in created.text
        assert "created_login" not in v1
        assert "updated_login" not in v1

        # Missing expected_version on existing profile returns 409 with safe current facts.
        missing_cas = client.put(
            "/timeline/api/profiles/alpha_ops",
            json={"display_name": "Overwrite Attempt"},
        )
        assert missing_cas.status_code == 409
        assert missing_cas.headers["cache-control"] == "no-store"
        assert missing_cas.json()["code"] == "stale_update"
        assert missing_cas.json()["current"] == v1
        assert "secret-login@example.invalid" not in missing_cas.text

        # Wrong expected_version returns 409 with safe current facts.
        stale_cas = client.put(
            "/timeline/api/profiles/alpha_ops",
            json={"display_name": "Stale Update", "expected_version": 9},
        )
        assert stale_cas.status_code == 409
        assert stale_cas.json()["code"] == "stale_update"
        assert stale_cas.json()["current"] == v1

        # Matching expected_version updates metadata, bumps version, preserves created_at.
        updated = client.put(
            "/timeline/api/profiles/alpha_ops",
            json={
                "display_name": "Alpha Ops v2",
                "bio": "",
                "avatar_artifact_id": avatar_2,
                "expected_version": 1,
            },
            headers={"X-Neenmachine-Author": "updater_cli"},
        )
        assert updated.status_code == 200
        assert updated.headers["cache-control"] == "no-store"
        v2 = updated.json()
        assert v2["handle"] == "alpha_ops"
        assert v2["display_name"] == "Alpha Ops v2"
        assert v2["bio"] == ""
        assert v2["avatar_artifact_id"] == avatar_2
        assert v2["avatar_url"] == f"/artifacts/api/files/{avatar_2}/raw"
        assert v2["version"] == 2
        assert v2["created_at"] == v1["created_at"]
        assert v2["updated_at"] > v1["updated_at"]

        # Clearing avatar_artifact_id by omitting it on PUT replaces it with None.
        cleared = client.put(
            "/timeline/api/profiles/alpha_ops",
            json={"display_name": "Alpha Ops v3", "expected_version": 2},
        )
        assert cleared.status_code == 200
        assert cleared.json()["avatar_artifact_id"] is None
        assert cleared.json()["avatar_url"] is None
        assert cleared.json()["version"] == 3

        # Handle is immutable and cannot be supplied as a body field.
        extra_handle = client.put(
            "/timeline/api/profiles/alpha_ops",
            json={
                "handle": "renamed_ops",
                "display_name": "Renamed",
                "expected_version": 3,
            },
        )
        assert extra_handle.status_code == 422
        assert extra_handle.json()["code"] == "invalid_request"
        assert "renamed_ops" not in extra_handle.text

        # Profile field validation boundaries and fixed data-free errors.
        for bad_handle in ("UPPER", "bad-dash", "a" * 31):
            bad_h = client.put(
                f"/timeline/api/profiles/{bad_handle}",
                json={"display_name": "Valid"},
            )
            assert bad_h.status_code == 422
            assert bad_h.json()["code"] == "invalid_handle"
            assert bad_handle not in bad_h.text

        for bad_payload in (
            {"display_name": ""},
            {"display_name": "   "},
            {"display_name": "a" * 81},
            {"display_name": "line1\nline2"},
            {"display_name": "bad\x00name"},
            {"display_name": "bad\u202ename"},
            {"display_name": "Valid", "bio": "b" * 161},
            {"display_name": "Valid", "bio": "bad\x07bio"},
            {"display_name": "Valid", "bio": None},
            {"display_name": "Valid", "avatar_artifact_id": "not-hex"},
            {"display_name": "Valid", "avatar_artifact_id": "A" * 32},
            {"display_name": "Valid", "expected_version": 0},
            {"display_name": "Valid", "expected_version": True},
            {"display_name": "Valid", "expected_version": "1"},
            {"display_name": "Valid", "secret_profile_key": "x"},
        ):
            bad_p = client.put(
                "/timeline/api/profiles/beta_ops",
                json=bad_payload,
            )
            assert bad_p.status_code == 422, f"expected 422 for {bad_payload}"
            assert bad_p.headers["cache-control"] == "no-store"
            assert bad_p.json()["code"] == "invalid_request"
            assert "secret_profile_key" not in bad_p.text

    with closing(connect("timeline")) as db:
        row = db.execute(
            "SELECT created_by, created_login, updated_by, updated_login "
            "FROM profiles WHERE handle = 'alpha_ops'"
        ).fetchone()
        assert dict(row) == {
            "created_by": "operator_cli",
            "created_login": "secret-login@example.invalid",
            "updated_by": "local",
            "updated_login": None,
        }


def test_profile_limit_200_blocks_201st_create_but_allows_existing_update():
    storage.initialize()
    with storage._transaction(write=True) as db:
        for index in range(MAX_PROFILES - 1):
            _seed_profile(db, f"agent_{index:03d}", offset_seconds=index)

    with TestClient(app) as client:
        # 200th profile succeeds.
        ok_200 = client.put(
            "/timeline/api/profiles/agent_199",
            json={"display_name": "Agent 199"},
        )
        assert ok_200.status_code == 201

        # 201st profile is refused with 409 profile_limit_reached.
        blocked_201 = client.put(
            "/timeline/api/profiles/agent_200",
            json={"display_name": "Agent 200"},
        )
        assert blocked_201.status_code == 409
        assert blocked_201.headers["cache-control"] == "no-store"
        assert blocked_201.json()["code"] == "profile_limit_reached"

        # Updating an existing profile while at 200 still succeeds.
        updated = client.put(
            "/timeline/api/profiles/agent_199",
            json={"display_name": "Agent 199 Updated", "expected_version": 1},
        )
        assert updated.status_code == 200
        assert updated.json()["version"] == 2

    with closing(connect("timeline")) as db:
        assert db.execute("SELECT count(1) FROM profiles").fetchone()[0] == MAX_PROFILES


def test_author_precedence_validation_and_login_nondisclosure():
    with TestClient(app) as client:
        cases = [
            (
                "p_claim_and_login",
                [
                    ("X-Neenmachine-Author", "  explicit_agent  "),
                    ("Tailscale-User-Login", "hidden-one@example.invalid"),
                ],
                "explicit_agent",
                "hidden-one@example.invalid",
            ),
            (
                "p_claim_only",
                [("X-Neenmachine-Author", "claim_only_agent")],
                "claim_only_agent",
                None,
            ),
            (
                "p_login_only",
                [("Tailscale-User-Login", "hidden-two@example.invalid")],
                "hidden-two@example.invalid",
                "hidden-two@example.invalid",
            ),
            (
                "p_multi_login_fallback",
                [
                    ("Tailscale-User-Login", "hidden-a@example.invalid"),
                    ("Tailscale-User-Login", "hidden-b@example.invalid"),
                ],
                "local",
                None,
            ),
            (
                "p_local_fallback",
                [],
                "local",
                None,
            ),
        ]
        post_ids: dict[str, str] = {}
        for handle, headers, _, _ in cases:
            prof = client.put(
                f"/timeline/api/profiles/{handle}",
                json={"display_name": f"Profile {handle}"},
                headers=headers,
            )
            assert prof.status_code == 201, prof.text
            assert "example.invalid" not in prof.text

            post = client.post(
                "/timeline/api/posts",
                json={"profile": handle, "body": f"update for {handle}"},
                headers=headers,
            )
            assert post.status_code == 201, post.text
            assert "example.invalid" not in post.text
            post_ids[handle] = post.json()["id"]

        # Read surfaces must never disclose Serve login.
        for path in (
            "/timeline/api/profiles",
            "/timeline/api/profiles/p_login_only",
            "/timeline/api/posts",
            f"/timeline/api/posts/{post_ids['p_login_only']}",
        ):
            res = client.get(path)
            assert res.status_code == 200
            assert "example.invalid" not in res.text

        # Invalid X-Neenmachine-Author headers are rejected with 422.
        for bad_headers in (
            [("X-Neenmachine-Author", "   ")],
            [("X-Neenmachine-Author", "a" * 101)],
            [("X-Neenmachine-Author", "bad\x07name")],
            [("X-Neenmachine-Author", "one"), ("X-Neenmachine-Author", "two")],
        ):
            bad = client.post(
                "/timeline/api/posts",
                json={"profile": "p_local_fallback", "body": "hello"},
                headers=bad_headers,
            )
            assert bad.status_code == 422
            assert bad.json()["code"] == "invalid_request"
            assert bad.headers["cache-control"] == "no-store"

    with closing(connect("timeline")) as db:
        for handle, _, expected_by, expected_login in cases:
            prow = db.execute(
                "SELECT created_by, created_login FROM profiles WHERE handle = ?",
                (handle,),
            ).fetchone()
            assert (prow["created_by"], prow["created_login"]) == (
                expected_by,
                expected_login,
            )
            srow = db.execute(
                "SELECT created_by, created_login FROM posts WHERE id = ?",
                (post_ids[handle],),
            ).fetchone()
            assert (srow["created_by"], srow["created_login"]) == (
                expected_by,
                expected_login,
            )


def test_post_create_validation_boundaries_links_replies_and_outbox_counts():
    with TestClient(app) as client:
        assert (
            client.put(
                "/timeline/api/profiles/alpha",
                json={"display_name": "Alpha"},
            ).status_code
            == 201
        )

        # Boundary lengths: 1 char, 280 chars with surrounding whitespace, 280 emoji scalars.
        one_char = client.post(
            "/timeline/api/posts",
            json={"profile": "alpha", "body": "x"},
        )
        assert one_char.status_code == 201
        assert one_char.headers["cache-control"] == "no-store"
        root_id = one_char.json()["id"]
        assert len(root_id) == 32
        assert one_char.json()["links"] == []
        assert one_char.json()["media"] == []
        assert one_char.json()["reply_to"] is None

        exact_280 = "a" * 280
        padded_280 = client.post(
            "/timeline/api/posts",
            json={"profile": "alpha", "body": f"  \r\n{exact_280}\r\n  "},
        )
        assert padded_280.status_code == 201
        assert padded_280.json()["body"] == exact_280

        emoji_280 = "\U0001f680" * 280
        emoji_resp = client.post(
            "/timeline/api/posts",
            json={"profile": "alpha", "body": emoji_280},
        )
        assert emoji_resp.status_code == 201
        assert emoji_resp.json()["body"] == emoji_280

        # Newline normalization, tab preservation, 4 ordered HTTP(S) links, and valid reply_to.
        links_4 = [
            "https://example.invalid/pull/1",
            "http://example.invalid:8080/run/2?tab=log",
            "https://example.invalid/doc#sec",
            "https://example.invalid/contact?email=user@example.invalid",
        ]
        reply = client.post(
            "/timeline/api/posts",
            json={
                "profile": "alpha",
                "body": "line 1\r\nline 2\rline 3\tcol",
                "links": links_4,
                "reply_to": root_id,
            },
        )
        assert reply.status_code == 201
        reply_data = reply.json()
        assert reply_data["body"] == "line 1\nline 2\nline 3\tcol"
        assert reply_data["links"] == links_4
        assert reply_data["reply_to"]["id"] == root_id

        detail = client.get(f"/timeline/api/posts/{root_id}").json()
        assert detail["reply_count"] == 1
        assert detail["replies"][0]["id"] == reply_data["id"]

        # Missing profile and missing parent return 404.
        missing_profile = client.post(
            "/timeline/api/posts",
            json={"profile": "missing_agent", "body": "hello"},
        )
        assert missing_profile.status_code == 404
        assert missing_profile.json()["code"] == "profile_not_found"

        missing_parent = client.post(
            "/timeline/api/posts",
            json={"profile": "alpha", "body": "hello", "reply_to": _hex32(999)},
        )
        assert missing_parent.status_code == 404
        assert missing_parent.json()["code"] == "post_not_found"

        # Reject invalid bodies, Unicode/control/format/surrogate, links, unknown fields.
        invalid_payloads = [
            {"profile": "alpha", "body": ""},
            {"profile": "alpha", "body": "   \n\t  "},
            {"profile": "alpha", "body": "a" * 281},
            {"profile": "alpha", "body": "bad\x00null"},
            {"profile": "alpha", "body": "\x0bleading_vtab"},
            {"profile": "alpha", "body": "mid\x0cformfeed"},
            {"profile": "alpha", "body": "ansi\x1b[31m"},
            {"profile": "alpha", "body": "bidi\u202eoverride"},
            {"profile": "alpha", "body": "zwsp\u200bchar"},
            {"profile": "alpha", "body": "linesep\u2028char"},
            {
                "profile": "alpha",
                "body": "ok",
                "links": ["https://example.invalid/a"] * 2,
            },
            {
                "profile": "alpha",
                "body": "ok",
                "links": [f"https://example.invalid/{i}" for i in range(5)],
            },
            {"profile": "alpha", "body": "ok", "links": ["javascript:alert(1)"]},
            {"profile": "alpha", "body": "ok", "links": ["ftp://example.invalid/x"]},
            {"profile": "alpha", "body": "ok", "links": ["/relative/path"]},
            {"profile": "alpha", "body": "ok", "links": ["//example.invalid/x"]},
            {
                "profile": "alpha",
                "body": "ok",
                "links": ["https://user:pass@example.invalid/x"],
            },
            {
                "profile": "alpha",
                "body": "ok",
                "links": ["https://user@example.invalid/x"],
            },
            {"profile": "alpha", "body": "ok", "links": ["https://@example.invalid/x"]},
            {
                "profile": "alpha",
                "body": "ok",
                "links": ["https://example.invalid:99999/x"],
            },
            {
                "profile": "alpha",
                "body": "ok",
                "links": ["https://example.invalid:0/x"],
            },
            {
                "profile": "alpha",
                "body": "ok",
                "links": ["https://example.invalid/a b"],
            },
            {
                "profile": "alpha",
                "body": "ok",
                "links": ["https://example.invalid/a\\b"],
            },
            {
                "profile": "alpha",
                "body": "ok",
                "links": ["https://example.invalid/" + "a" * 2048],
            },
            {"profile": "alpha", "body": "ok", "reply_to": "not-hex"},
            {"profile": "alpha", "body": "ok", "secret_canary_field": "val"},
        ]
        for payload in invalid_payloads:
            bad = client.post("/timeline/api/posts", json=payload)
            assert bad.status_code == 422, f"expected 422 for {payload}"
            assert bad.headers["cache-control"] == "no-store"
            assert bad.json()["code"] == "invalid_request"
            assert "secret_canary_field" not in bad.text
            assert "user:pass" not in bad.text

        # Unpaired UTF-16 surrogate in JSON, invalid UTF-8 bytes, and malformed JSON.
        for raw, expected_status in (
            (b'{"profile":"alpha","body":"bad\\uD800surrogate"}', 422),
            (b'{"profile":"alpha","body":"\xff"}', 400),
            (b'{"profile":"alpha",', 422),
            (b'["not-an-object"]', 422),
        ):
            bad = client.post(
                "/timeline/api/posts",
                content=raw,
                headers={"Content-Type": "application/json"},
            )
            assert bad.status_code == expected_status
            assert bad.json()["code"] == "invalid_request"
            assert bad.headers["cache-control"] == "no-store"

    # Exactly the 4 successful posts emit receipts; failed writes emit 0; schema stays exact v1.
    with closing(connect("timeline")) as db:
        assert db.execute("SELECT count(1) FROM posts").fetchone()[0] == 4
        assert db.execute("SELECT count(1) FROM activity_events").fetchone()[0] == 4
        assert storage._schema(db) == storage._expected_v1_schema()


def test_post_and_links_insert_is_atomic_on_failure():
    with TestClient(app, raise_server_exceptions=False) as client:
        assert (
            client.put(
                "/timeline/api/profiles/alpha",
                json={"display_name": "Alpha"},
            ).status_code
            == 201
        )
        # Inject a write failure on the second link row after startup schema check.
        with closing(connect("timeline")) as db:
            db.execute(
                "CREATE TRIGGER fail_second_link BEFORE INSERT ON post_links "
                "WHEN NEW.position = 1 BEGIN SELECT RAISE(ABORT, 'injected link failure'); END"
            )
            db.commit()

        failed = client.post(
            "/timeline/api/posts",
            json={
                "profile": "alpha",
                "body": "must roll back completely",
                "links": [
                    "https://example.invalid/one",
                    "https://example.invalid/two",
                ],
            },
        )
        assert failed.status_code == 500
        assert failed.headers["cache-control"] == "no-store"

    with closing(connect("timeline")) as db:
        assert db.execute("SELECT count(1) FROM posts").fetchone()[0] == 0
        assert db.execute("SELECT count(1) FROM post_links").fetchone()[0] == 0
        assert db.execute("SELECT count(1) FROM activity_events").fetchone()[0] == 0


def test_request_guard_enforces_origin_and_allowed_logins_on_writes(monkeypatch):
    with TestClient(app) as client:
        # Cross-origin profile PUT is denied with no-store and writes nothing.
        blocked_put = client.put(
            "/timeline/api/profiles/alpha",
            json={"display_name": "Alpha"},
            headers={
                "Origin": "https://evil.example",
                "Host": "testserver",
                "Sec-Fetch-Site": "cross-site",
            },
        )
        assert blocked_put.status_code == 403
        assert blocked_put.headers["cache-control"] == "no-store"
        assert client.get("/timeline/api/profiles/alpha").status_code == 404

        # Same-origin browser PUT succeeds.
        same_origin_put = client.put(
            "/timeline/api/profiles/alpha",
            json={"display_name": "Alpha"},
            headers={
                "Origin": "https://testserver",
                "Host": "testserver",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert same_origin_put.status_code == 201

        # Cross-origin POST is denied and writes nothing.
        blocked_post = client.post(
            "/timeline/api/posts",
            json={"profile": "alpha", "body": "blocked"},
            headers={"Origin": "https://evil.example", "Host": "testserver"},
        )
        assert blocked_post.status_code == 403
        assert blocked_post.headers["cache-control"] == "no-store"
        assert client.get("/timeline/api/posts").json()["posts"] == []

        # NM_ALLOWED_LOGINS denies unlisted Tailscale login and allows listed login.
        monkeypatch.setenv("NM_ALLOWED_LOGINS", "allowed@example.invalid")
        denied_login = client.post(
            "/timeline/api/posts",
            json={"profile": "alpha", "body": "denied"},
            headers={"Tailscale-User-Login": "other@example.invalid"},
        )
        assert denied_login.status_code == 403
        assert denied_login.headers["cache-control"] == "no-store"

        allowed_login = client.post(
            "/timeline/api/posts",
            json={"profile": "alpha", "body": "allowed"},
            headers={"Tailscale-User-Login": "allowed@example.invalid"},
        )
        assert allowed_login.status_code == 201


def test_write_and_error_logs_never_contain_user_content_or_logins():
    canaries = [
        "CANARY_DISPLAY_91a2",
        "CANARY_BIO_77b3",
        "CANARY_BODY_55c4",
        "canary-url-88d5.invalid",
        "canary-author-44e6",
        "canary-login-33f7@example.invalid",
    ]
    with TestClient(app) as client:
        prof = client.put(
            "/timeline/api/profiles/alpha",
            json={
                "display_name": canaries[0],
                "bio": canaries[1],
            },
            headers={
                "X-Neenmachine-Author": canaries[4],
                "Tailscale-User-Login": canaries[5],
            },
        )
        assert prof.status_code == 201

        post = client.post(
            "/timeline/api/posts",
            json={
                "profile": "alpha",
                "body": canaries[2],
                "links": [f"https://{canaries[3]}/item"],
            },
            headers={
                "X-Neenmachine-Author": canaries[4],
                "Tailscale-User-Login": canaries[5],
            },
        )
        assert post.status_code == 201

    log_text = (log_dir() / "timeline.log").read_text(encoding="utf-8")
    assert "timeline profile write" in log_text
    assert "timeline post created" in log_text
    for canary in canaries:
        assert canary not in log_text


def test_post_created_outbox_exact_canonical_shape_and_nested_author_fallbacks():
    with TestClient(app) as client:
        # Profile create and update must emit zero activity events.
        prof_1 = client.put(
            "/timeline/api/profiles/alpha_ops",
            json={
                "display_name": "Alpha Display Canary",
                "bio": "Bio Canary Text",
            },
            headers={
                "X-Neenmachine-Author": "operator_cli",
                "Tailscale-User-Login": "op-login@example.invalid",
            },
        )
        assert prof_1.status_code == 201
        prof_2 = client.put(
            "/timeline/api/profiles/alpha_ops",
            json={
                "display_name": "Alpha Display Updated",
                "bio": "Updated Bio Canary",
                "expected_version": 1,
            },
        )
        assert prof_2.status_code == 200
        assert client.get("/timeline/api/events").json() == {
            "events": [],
            "next_after": 0,
            "has_more": False,
        }

        cases = [
            (
                "claim_and_login",
                [
                    ("X-Neenmachine-Author", "  explicit_agent  "),
                    ("Tailscale-User-Login", "hidden-one@example.invalid"),
                ],
                {"name": "explicit_agent", "login": "hidden-one@example.invalid"},
            ),
            (
                "claim_only",
                [("X-Neenmachine-Author", "claim_only_agent")],
                {"name": "claim_only_agent", "login": None},
            ),
            (
                "login_only",
                [("Tailscale-User-Login", "  hidden-two@example.invalid  ")],
                {
                    "name": "hidden-two@example.invalid",
                    "login": "hidden-two@example.invalid",
                },
            ),
            (
                "multi_login_fallback",
                [
                    ("Tailscale-User-Login", "hidden-a@example.invalid"),
                    ("Tailscale-User-Login", "hidden-b@example.invalid"),
                ],
                {"name": "local", "login": None},
            ),
            (
                "blank_login_fallback",
                [("Tailscale-User-Login", "   ")],
                {"name": "local", "login": None},
            ),
            (
                "no_headers_fallback",
                [],
                {"name": "local", "login": None},
            ),
        ]

        created_posts: list[tuple[dict, dict[str, str | None]]] = []
        for idx, (label, headers, expected_author) in enumerate(cases):
            body_canary = f"BODY_CANARY_{label}_{idx}"
            link_canary = f"https://link-canary-{idx}.example.invalid/item"
            resp = client.post(
                "/timeline/api/posts",
                json={
                    "profile": "alpha_ops",
                    "body": body_canary,
                    "links": [link_canary],
                    "reply_to": created_posts[0][0]["id"] if idx == 1 else None,
                },
                headers=headers,
            )
            assert resp.status_code == 201, resp.text
            created_posts.append((resp.json(), expected_author))

        feed_resp = client.get("/timeline/api/events")
        assert feed_resp.status_code == 200
        assert feed_resp.headers["cache-control"] == "no-store"
        feed = feed_resp.json()
        assert set(feed.keys()) == {"events", "next_after", "has_more"}
        assert feed["has_more"] is False
        assert len(feed["events"]) == len(cases)
        assert feed["next_after"] == feed["events"][-1]["id"]

        for event, (post, expected_author) in zip(
            feed["events"], created_posts, strict=True
        ):
            assert event == {
                "id": event["id"],
                "kind": "post_created",
                "object_id": post["id"],
                "event_title": "@alpha_ops posted an update",
                "author": expected_author,
                "occurred_at": post["created_at"],
                "metadata": {
                    "profile_handle": "alpha_ops",
                    "post_id": post["id"],
                },
            }
            assert set(event.keys()) == {
                "id",
                "kind",
                "object_id",
                "event_title",
                "author",
                "occurred_at",
                "metadata",
            }
            assert set(event["author"].keys()) == {"name", "login"}
            assert set(event["metadata"].keys()) == {"profile_handle", "post_id"}

        # Never duplicate post body, links, bio, display_name, or reply_to in outbox wire output.
        for forbidden in (
            "BODY_CANARY_",
            "link-canary-",
            "Bio Canary",
            "Alpha Display",
            "reply_to",
        ):
            assert forbidden not in feed_resp.text

        # Public timeline read endpoints still never disclose Serve login.
        for public_path in (
            "/timeline/api/profiles",
            "/timeline/api/profiles/alpha_ops",
            "/timeline/api/posts",
            f"/timeline/api/posts/{created_posts[0][0]['id']}",
        ):
            pub = client.get(public_path)
            assert pub.status_code == 200
            for secret_login in (
                "op-login@example.invalid",
                "hidden-one@example.invalid",
                "hidden-two@example.invalid",
                "hidden-a@example.invalid",
                "hidden-b@example.invalid",
            ):
                assert secret_login not in pub.text

    # Stored v1 schema remains byte-for-byte unchanged and outbox rows carry no post content.
    with closing(connect("timeline")) as db:
        assert storage._schema(db) == storage._expected_v1_schema()
        raw_rows = db.execute(
            "SELECT event_title, metadata_json FROM activity_events"
        ).fetchall()
        assert len(raw_rows) == len(cases)
        for row in raw_rows:
            assert "BODY_CANARY_" not in row["metadata_json"]
            assert "link-canary-" not in row["metadata_json"]
            assert row["event_title"] == "@alpha_ops posted an update"


def test_post_and_outbox_atomicity_with_failure_injection():
    with TestClient(app, raise_server_exceptions=False) as client:
        assert (
            client.put(
                "/timeline/api/profiles/alpha",
                json={"display_name": "Alpha"},
            ).status_code
            == 201
        )
        # Seed one committed post first to confirm failed transactions never disturb prior state.
        ok = client.post(
            "/timeline/api/posts",
            json={
                "profile": "alpha",
                "body": "baseline committed post",
                "links": ["https://example.invalid/baseline"],
            },
        )
        assert ok.status_code == 201
        baseline_id = ok.json()["id"]

        # 1. Inject failure BEFORE INSERT on activity_events -> posts and post_links roll back.
        with closing(connect("timeline")) as db:
            db.execute(
                "CREATE TRIGGER abort_outbox BEFORE INSERT ON activity_events "
                "BEGIN SELECT RAISE(ABORT, 'injected outbox failure'); END"
            )
            db.commit()

        failed_outbox = client.post(
            "/timeline/api/posts",
            json={
                "profile": "alpha",
                "body": "must roll back when outbox fails",
                "links": ["https://example.invalid/rolled-back-1"],
            },
        )
        assert failed_outbox.status_code == 500
        assert failed_outbox.headers["cache-control"] == "no-store"
        assert failed_outbox.json() == {
            "code": "internal_error",
            "detail": "timeline could not complete the request.",
        }

        with closing(connect("timeline")) as db:
            assert db.execute("SELECT count(1) FROM posts").fetchone()[0] == 1
            assert db.execute("SELECT count(1) FROM post_links").fetchone()[0] == 1
            assert db.execute("SELECT count(1) FROM activity_events").fetchone()[0] == 1

        # 2. Inject deferred COMMIT failure AFTER INSERT on activity_events -> all tables roll back.
        with closing(connect("timeline")) as db:
            db.executescript(
                """
                DROP TRIGGER abort_outbox;
                CREATE TABLE fail_commit (
                    post_id TEXT REFERENCES posts(id) DEFERRABLE INITIALLY DEFERRED
                );
                CREATE TRIGGER fail_after_outbox AFTER INSERT ON activity_events
                BEGIN
                    INSERT INTO fail_commit (post_id) VALUES ('00000000000000000000000000000000');
                END;
                """
            )

        failed_commit = client.post(
            "/timeline/api/posts",
            json={
                "profile": "alpha",
                "body": "must roll back when commit fails after outbox insert",
                "links": ["https://example.invalid/rolled-back-2"],
            },
        )
        assert failed_commit.status_code == 500
        assert failed_commit.headers["cache-control"] == "no-store"

        with closing(connect("timeline")) as db:
            assert db.execute("SELECT count(1) FROM posts").fetchone()[0] == 1
            assert db.execute("SELECT count(1) FROM post_links").fetchone()[0] == 1
            assert db.execute("SELECT count(1) FROM activity_events").fetchone()[0] == 1
            # Clean up injected test objects so schema returns to exact v1.
            db.executescript(
                """
                DROP TRIGGER fail_after_outbox;
                DROP TABLE fail_commit;
                """
            )
            assert storage._schema(db) == storage._expected_v1_schema()

        # 3. Subsequent normal post commits both post and outbox receipt cleanly.
        recovered = client.post(
            "/timeline/api/posts",
            json={"profile": "alpha", "body": "post after recovery"},
        )
        assert recovered.status_code == 201
        recovered_id = recovered.json()["id"]

        events = client.get("/timeline/api/events").json()["events"]
        assert [e["object_id"] for e in events] == [baseline_id, recovered_id]
        assert events[1]["id"] > events[0]["id"]


def test_activity_events_author_bounds_reject_before_write_and_data_free():
    with TestClient(app) as client:
        assert (
            client.put(
                "/timeline/api/profiles/alpha",
                json={"display_name": "Alpha"},
            ).status_code
            == 201
        )

        # Login-only fallback > 100 chars fails closed (422) without writing post or outbox row.
        overlong_login_101 = "u" * 85 + "@example.invalid"
        assert len(overlong_login_101) == 101
        too_long_fallback = client.post(
            "/timeline/api/posts",
            json={"profile": "alpha", "body": "should reject"},
            headers={"Tailscale-User-Login": overlong_login_101},
        )
        assert too_long_fallback.status_code == 422
        assert too_long_fallback.headers["cache-control"] == "no-store"
        assert too_long_fallback.json()["code"] == "invalid_request"
        assert overlong_login_101 not in too_long_fallback.text

        # Same 101-char login WITH a <=100-char X-Neenmachine-Author succeeds (login max is 320).
        valid_long_login = client.post(
            "/timeline/api/posts",
            json={"profile": "alpha", "body": "claim keeps name within 100 chars"},
            headers={
                "X-Neenmachine-Author": "short_agent",
                "Tailscale-User-Login": overlong_login_101,
            },
        )
        assert valid_long_login.status_code == 201

        # Login > 320 chars fails closed even with a short claim.
        overlong_login_321 = "x" * 305 + "@example.invalid"
        assert len(overlong_login_321) == 321
        too_long_login = client.post(
            "/timeline/api/posts",
            json={"profile": "alpha", "body": "should reject login > 320"},
            headers={
                "X-Neenmachine-Author": "short_agent",
                "Tailscale-User-Login": overlong_login_321,
            },
        )
        assert too_long_login.status_code == 422
        assert too_long_login.json()["code"] == "invalid_request"
        assert overlong_login_321 not in too_long_login.text

        # Control/non-printable characters in Tailscale-User-Login fail closed without echoing.
        bad_login = "bad\x07canary@example.invalid"
        rejected_ctrl = client.post(
            "/timeline/api/posts",
            json={"profile": "alpha", "body": "should reject bad login"},
            headers={
                "X-Neenmachine-Author": "short_agent",
                "Tailscale-User-Login": bad_login,
            },
        )
        assert rejected_ctrl.status_code == 422
        assert rejected_ctrl.json()["code"] == "invalid_request"
        assert "canary" not in rejected_ctrl.text

        # Verify only the single valid post committed to both posts and activity_events.
        events = client.get("/timeline/api/events").json()["events"]
        assert len(events) == 1
        assert events[0]["author"] == {
            "name": "short_agent",
            "login": overlong_login_101,
        }
        assert len(client.get("/timeline/api/posts").json()["posts"]) == 1


def test_events_feed_ascending_pagination_bounds_duplicate_free_continuation_and_gaps():
    with TestClient(app, raise_server_exceptions=False) as client:
        assert (
            client.put(
                "/timeline/api/profiles/alpha",
                json={"display_name": "Alpha"},
            ).status_code
            == 201
        )
        assert (
            client.put(
                "/timeline/api/profiles/beta",
                json={"display_name": "Beta"},
            ).status_code
            == 201
        )

        # Empty feed preserves input cursor.
        assert client.get("/timeline/api/events").json() == {
            "events": [],
            "next_after": 0,
            "has_more": False,
        }

        created_ids: list[str] = []
        for idx in range(7):
            handle = "alpha" if idx % 2 == 0 else "beta"
            if idx == 3:
                # Inject one failed commit in the middle so AUTOINCREMENT advances across a gap.
                with closing(connect("timeline")) as db:
                    db.executescript(
                        """
                        CREATE TABLE gap_fail (
                            post_id TEXT REFERENCES posts(id) DEFERRABLE INITIALLY DEFERRED
                        );
                        CREATE TRIGGER gap_after_outbox AFTER INSERT ON activity_events
                        BEGIN
                            INSERT INTO gap_fail (post_id) VALUES ('00000000000000000000000000000000');
                        END;
                        """
                    )
                assert (
                    client.post(
                        "/timeline/api/posts",
                        json={"profile": handle, "body": "rolled back mid-stream"},
                    ).status_code
                    == 500
                )
                with closing(connect("timeline")) as db:
                    db.executescript(
                        "DROP TRIGGER gap_after_outbox; DROP TABLE gap_fail;"
                    )
                    # Also advance sqlite_sequence to verify cursor paging bridges sparse id jumps.
                    db.execute(
                        "UPDATE sqlite_sequence SET seq = seq + 5 WHERE name = 'activity_events'"
                    )
                    db.commit()
            resp = client.post(
                "/timeline/api/posts",
                json={"profile": handle, "body": f"update {idx}"},
            )
            assert resp.status_code == 201
            created_ids.append(resp.json()["id"])

        # Walk all 7 events ascending with limit=3: strictly increasing, no duplicates, no gaps.
        seen_post_ids: list[str] = []
        seen_event_ids: list[int] = []
        after = 0
        pages_read = 0
        while True:
            page_resp = client.get(
                "/timeline/api/events", params={"after": str(after), "limit": "3"}
            )
            assert page_resp.status_code == 200
            assert page_resp.headers["cache-control"] == "no-store"
            page = page_resp.json()
            pages_read += 1
            ids = [e["id"] for e in page["events"]]
            assert ids == sorted(ids)
            assert len(ids) == len(set(ids))
            assert all(event_id > after for event_id in ids)
            seen_event_ids.extend(ids)
            seen_post_ids.extend(e["object_id"] for e in page["events"])
            assert page["next_after"] == (ids[-1] if ids else after)
            after = page["next_after"]
            if not page["has_more"]:
                break

        assert pages_read == 3
        assert seen_post_ids == created_ids
        assert seen_event_ids == sorted(seen_event_ids)
        # Confirm an AUTOINCREMENT gap was actually bridged seamlessly.
        assert seen_event_ids[3] > seen_event_ids[2] + 1

        # Exact boundary page where count == limit has has_more=False.
        exact = client.get(
            "/timeline/api/events",
            params={"after": str(seen_event_ids[2]), "limit": "4"},
        ).json()
        assert [e["id"] for e in exact["events"]] == seen_event_ids[3:]
        assert exact["next_after"] == seen_event_ids[-1]
        assert exact["has_more"] is False

        # Duplicate-free continuation at tip returns empty and preserves cursor.
        tip = client.get("/timeline/api/events", params={"after": str(after)}).json()
        assert tip == {"events": [], "next_after": after, "has_more": False}

        # High cursor up to MAX_INTEGER returns empty and preserves cursor.
        high = client.get(
            "/timeline/api/events", params={"after": str(MAX_INTEGER)}
        ).json()
        assert high == {"events": [], "next_after": MAX_INTEGER, "has_more": False}

        # New posts arriving after catching up continue cleanly with zero duplicates.
        newer_ids = []
        for idx in range(2):
            resp = client.post(
                "/timeline/api/posts",
                json={"profile": "alpha", "body": f"newer {idx}"},
            )
            assert resp.status_code == 201
            newer_ids.append(resp.json()["id"])

        cont = client.get("/timeline/api/events", params={"after": str(after)}).json()
        assert [e["object_id"] for e in cont["events"]] == newer_ids
        assert all(e["id"] > after for e in cont["events"])
        assert cont["has_more"] is False
        assert cont["next_after"] == cont["events"][-1]["id"]

        # Replay from an earlier cursor returns identical immutable events.
        replay = client.get(
            "/timeline/api/events",
            params={"after": str(seen_event_ids[0]), "limit": "2"},
        ).json()
        assert [e["id"] for e in replay["events"]] == seen_event_ids[1:3]
        assert replay["next_after"] == seen_event_ids[2]
        assert replay["has_more"] is True

        # Malformed cursors fail closed with fixed data-free 422.
        expected_cursor_error = {
            "code": "invalid_cursor",
            "detail": f"after must be a canonical decimal integer from 0 to {MAX_INTEGER}.",
        }
        for bad_after in (
            "",
            "00",
            "01",
            "+1",
            "-1",
            " 1",
            "1 ",
            "abc_canary",
            "1.0",
            str(MAX_INTEGER + 1),
            "99999999999999999999",
            created_ids[0],
            encode_post_cursor(1),
        ):
            bad = client.get("/timeline/api/events", params={"after": bad_after})
            assert bad.status_code == 422, (bad_after, bad.status_code, bad.text)
            assert bad.headers["cache-control"] == "no-store"
            assert bad.json() == expected_cursor_error

        # Out-of-bounds and non-canonical limits fail closed with fixed data-free 422.
        expected_limit_error = {
            "code": "invalid_request",
            "detail": f"limit must be a canonical decimal integer from 1 to {MAX_EVENT_LIMIT}.",
        }
        for bad_limit in (
            "",
            "0",
            "-1",
            "01",
            "+1",
            " 1",
            "1 ",
            str(MAX_EVENT_LIMIT + 1),
            "abc_canary",
            "1.5",
        ):
            bad = client.get("/timeline/api/events", params={"limit": bad_limit})
            assert bad.status_code == 422, (bad_limit, bad.status_code, bad.text)
            assert bad.headers["cache-control"] == "no-store"
            assert bad.json() == expected_limit_error

        # Repeated query parameters fail closed with fixed data-free 422.
        for dup_query in (
            "after=0&after=1",
            "limit=1&limit=2",
            "canary_param=1&canary_param=2",
        ):
            bad = client.get(f"/timeline/api/events?{dup_query}")
            assert bad.status_code == 422
            assert bad.headers["cache-control"] == "no-store"
            assert bad.json()["code"] == "invalid_request"
            assert "canary_param" not in bad.text


def test_events_feed_default_limit_100_and_max_limit_200():
    storage.initialize()
    with storage._transaction(write=True) as db:
        _seed_profile(db, "alpha")
        for idx in range(DEFAULT_EVENT_LIMIT + 5):
            pid = _hex32(1000 + idx)
            stamp = _stamp(idx)
            db.execute(
                """INSERT INTO activity_events (
                     kind, object_id, event_title, author_name, author_login,
                     occurred_at, metadata_json
                   ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    "post_created",
                    pid,
                    "@alpha posted an update",
                    "local",
                    None,
                    stamp,
                    f'{{"post_id":"{pid}","profile_handle":"alpha"}}',
                ),
            )

    with TestClient(app) as client:
        default_page = client.get("/timeline/api/events").json()
        assert len(default_page["events"]) == DEFAULT_EVENT_LIMIT
        assert default_page["has_more"] is True
        assert default_page["next_after"] == default_page["events"][-1]["id"]

        tail_page = client.get(
            "/timeline/api/events", params={"after": str(default_page["next_after"])}
        ).json()
        assert len(tail_page["events"]) == 5
        assert tail_page["has_more"] is False

        max_page = client.get(
            "/timeline/api/events", params={"limit": str(MAX_EVENT_LIMIT)}
        ).json()
        assert len(max_page["events"]) == DEFAULT_EVENT_LIMIT + 5
        assert max_page["has_more"] is False


def test_corrupt_activity_event_row_fails_closed_without_leaking_data():
    canary = "CORRUPT_CANARY_99a1"
    storage.initialize()
    with storage._transaction(write=True) as db:
        db.execute(
            """INSERT INTO activity_events (
                 kind, object_id, event_title, author_name, author_login,
                 occurred_at, metadata_json
               ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                "post_created",
                _hex32(1),
                "@alpha posted an update",
                f"bad\x07{canary}",
                None,
                _stamp(1),
                f'{{"post_id":"{_hex32(1)}","profile_handle":"alpha"}}',
            ),
        )

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/timeline/api/events")

    assert resp.status_code == 500
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json() == {
        "code": "internal_error",
        "detail": "timeline could not complete the request.",
    }
    assert canary not in resp.text

    log_text = (log_dir() / "timeline.log").read_text(encoding="utf-8")
    assert "unexpected timeline request failure" in log_text
    assert canary not in log_text
    assert "Traceback" not in log_text


_LINK_URL_PREFIX = "https://example.invalid/"
_ACCEPTED_LINK_URLS: tuple[tuple[str, str], ...] = (
    ("bare_origin", "https://example.invalid"),
    ("root_path", "https://example.invalid/"),
    ("normal_path", "https://example.invalid/pull/123"),
    ("port_and_query", "http://example.invalid:8080/run/2?tab=log"),
    ("fragment", "https://example.invalid/doc#sec"),
    ("query_and_fragment_no_slash", "https://example.invalid?a=1#top"),
    ("at_in_path", "https://example.invalid/@handle/status"),
    ("at_in_query", "https://example.invalid/contact?email=user@example.invalid"),
    ("uppercase_scheme_and_host", "HTTP://EXAMPLE.INVALID/path"),
    ("single_label_host", "http://localhost:8080/healthz"),
    ("fqdn_trailing_dot", "http://example.invalid./a"),
    ("max_port_hyphen_label", "https://sub-1.example.invalid:65535/p"),
    ("ipv4_with_port_query_fragment", "http://127.0.0.1:8080/status?ok=1#top"),
    ("ipv4_zeroes", "http://0.0.0.0/a"),
    ("ipv6_loopback", "http://[::1]/a"),
    ("ipv6_loopback_with_port", "https://[::1]:8080/a"),
    ("ipv6_compressed", "https://[2001:db8::1]/path?x=1#y"),
    ("ipv6_full", "http://[2001:0db8:85a3:0000:0000:8a2e:0370:7334]/a"),
    ("ipv6_ipv4_mapped", "http://[::ffff:127.0.0.1]/a"),
    ("punycode_host", "https://xn--bcher-kva.example/path"),
    ("brackets_and_braces_in_rest", "https://example.invalid/filter[a]=1&b={c}"),
    (
        "unicode_in_path_and_query",
        "https://example.invalid/docs/caf\u00e9?q=\U0001f680",
    ),
    (
        "exact_2048_code_points_non_bmp",
        f"{_LINK_URL_PREFIX}{'\U0001f680' * (2048 - len(_LINK_URL_PREFIX))}",
    ),
)

_REJECTED_LINK_URLS: tuple[tuple[str, str], ...] = (
    ("empty", ""),
    ("javascript_scheme", "javascript:alert(1)"),
    ("data_scheme", "data:text/html,hi"),
    ("file_scheme", "file:///etc/passwd"),
    ("ftp_scheme", "ftp://example.invalid/file"),
    ("relative_path", "/relative/path"),
    ("scheme_relative", "//example.invalid/a"),
    ("missing_double_slash", "http:example.invalid/a"),
    ("missing_host", "https://"),
    ("empty_host_before_path", "https:///path"),
    ("empty_host_before_query", "https://?q=1"),
    ("empty_host_before_fragment", "https://#frag"),
    ("user_and_password", "https://user:pass@example.invalid/a"),
    ("user_only", "https://user@example.invalid/a"),
    ("empty_userinfo", "https://@example.invalid/a"),
    ("ipvfuture_literal", "http://[v1.fe]/a"),
    ("port_over_65535", "http://example.com:65536/a"),
    ("port_zero", "http://example.com:0/a"),
    ("empty_port", "http://example.com:/a"),
    ("leading_zero_port", "http://example.com:080/a"),
    ("multiple_colons", "http://example.com:80:80/a"),
    ("non_numeric_port", "http://example.com:abc/a"),
    ("empty_host_with_port", "http://:80/a"),
    ("non_ipv6_in_brackets", "http://[foo]/a"),
    ("ipv6_zone_id", "http://[::1%25eth0]/a"),
    ("empty_brackets", "http://[]/a"),
    ("unclosed_bracket", "http://[::1/a"),
    ("unopened_bracket", "http://::1]/a"),
    ("trailing_text_after_bracket", "http://[::1]extra/a"),
    ("double_ipv6_compression", "http://[1::2::3]/a"),
    ("zero_length_ipv6_compression", "http://[1:2:3:4:5:6:7::8]/a"),
    ("too_many_ipv6_groups", "http://[1:2:3:4:5:6:7:8:9]/a"),
    ("ipv4_inside_brackets", "http://[127.0.0.1]/a"),
    ("ipv4_before_compression", "http://[127.0.0.1::]/a"),
    ("ipv6_bad_ipv4_tail", "http://[::ffff:256.0.0.1]/a"),
    ("ipv4_octet_over_255", "http://256.256.256.256/a"),
    ("ipv4_shorthand", "http://127.1/a"),
    ("ipv4_hex_shorthand", "http://0x7f.1/a"),
    ("ipv4_leading_zero_octet", "http://127.0.0.01/a"),
    ("numeric_final_label", "http://foo.123/a"),
    ("empty_hostname_label", "http://example..com/a"),
    ("leading_dot_hostname", "http://.example.com/a"),
    ("leading_hyphen_label", "http://-example.com/a"),
    ("trailing_hyphen_label", "http://example-.com/a"),
    ("forbidden_host_char", "http://ex<a>mple.com/a"),
    ("non_ascii_host", "http://b\u00fccher.example/a"),
    ("label_over_63_chars", f"http://{'a' * 64}.example/a"),
    ("hostname_over_253_chars", f"http://{('a' * 50 + '.') * 5}com/a"),
    ("backslash_in_path", "https://example.invalid/a\\b"),
    ("space_in_path", "https://example.invalid/with space"),
    ("newline_in_path", "https://example.invalid/\nline"),
    ("tab_in_path", "https://example.invalid/\tcol"),
    ("nbsp_in_path", "https://example.invalid/\u00a0nbsp"),
    ("bidi_override", "https://example.invalid/\u202ebidi"),
    ("zero_width_space", "https://example.invalid/\u200bzwsp"),
    ("line_separator", "https://example.invalid/\u2028sep"),
    ("nul_control", "https://example.invalid/\x00nul"),
    ("over_2048_ascii", f"{_LINK_URL_PREFIX}{'a' * (2049 - len(_LINK_URL_PREFIX))}"),
    (
        "over_2048_code_points_non_bmp",
        f"{_LINK_URL_PREFIX}{'\U0001f680' * (2049 - len(_LINK_URL_PREFIX))}",
    ),
)


def test_post_links_enforce_shared_lexical_url_contract_table():
    with TestClient(app) as client:
        assert (
            client.put(
                "/timeline/api/profiles/alpha",
                json={"display_name": "Alpha"},
            ).status_code
            == 201
        )

        for label, url in _ACCEPTED_LINK_URLS:
            created = client.post(
                "/timeline/api/posts",
                json={"profile": "alpha", "body": f"ok {label}", "links": [url]},
            )
            assert created.status_code == 201, f"expected 201 for {label}: {url!r}"
            post = created.json()
            assert post["links"] == [url], f"round-trip mismatch for {label}"
            fetched = client.get(f"/timeline/api/posts/{post['id']}")
            assert fetched.status_code == 200, f"expected 200 read for {label}"
            assert fetched.json()["post"]["links"] == [url]

        for label, url in _REJECTED_LINK_URLS:
            rejected = client.post(
                "/timeline/api/posts",
                json={"profile": "alpha", "body": f"bad {label}", "links": [url]},
            )
            assert rejected.status_code == 422, f"expected 422 for {label}: {url!r}"
            assert rejected.headers["cache-control"] == "no-store"
            assert rejected.json()["code"] == "invalid_request"

        # Unpaired UTF-16 surrogate in JSON link string is also rejected cleanly.
        surrogate = client.post(
            "/timeline/api/posts",
            content=b'{"profile":"alpha","body":"bad surrogate","links":["https://example.invalid/\\uD800"]}',
            headers={"Content-Type": "application/json"},
        )
        assert surrogate.status_code == 422
        assert surrogate.headers["cache-control"] == "no-store"
        assert surrogate.json()["code"] == "invalid_request"


def test_post_media_validation_ordering_atomicity_and_log_nondisclosure():
    media_ids = [_hex32(101), _hex32(102), _hex32(103), _hex32(104), _hex32(105)]
    alt_canary = "SECRET_ALT_CANARY_DO_NOT_LOG"
    emoji_alt_500 = "\U0001f680" * 500
    with TestClient(app, raise_server_exceptions=False) as client:
        assert (
            client.put(
                "/timeline/api/profiles/alpha",
                json={"display_name": "Alpha", "avatar_artifact_id": _hex32(200)},
            ).status_code
            == 201
        )

        # Explicit empty media list is accepted.
        empty_media = client.post(
            "/timeline/api/posts",
            json={"profile": "alpha", "body": "no images", "media": []},
        )
        assert empty_media.status_code == 201
        assert empty_media.json()["media"] == []

        # Up to 4 ordered media items with required normalized alt text and computed raw_url.
        created = client.post(
            "/timeline/api/posts",
            json={
                "profile": "alpha",
                "body": "four attached charts",
                "media": [
                    {
                        "artifact_id": media_ids[0],
                        "alt": f"  {alt_canary}\r\nline 2\tcol  ",
                    },
                    {"artifact_id": media_ids[1], "alt": "x"},
                    {"artifact_id": media_ids[2], "alt": emoji_alt_500},
                    {"artifact_id": media_ids[3], "alt": "fourth chart"},
                ],
            },
        )
        assert created.status_code == 201
        post_data = created.json()
        expected_media = [
            {
                "artifact_id": media_ids[0],
                "alt": f"{alt_canary}\nline 2\tcol",
                "raw_url": f"/artifacts/api/files/{media_ids[0]}/raw",
            },
            {
                "artifact_id": media_ids[1],
                "alt": "x",
                "raw_url": f"/artifacts/api/files/{media_ids[1]}/raw",
            },
            {
                "artifact_id": media_ids[2],
                "alt": emoji_alt_500,
                "raw_url": f"/artifacts/api/files/{media_ids[2]}/raw",
            },
            {
                "artifact_id": media_ids[3],
                "alt": "fourth chart",
                "raw_url": f"/artifacts/api/files/{media_ids[3]}/raw",
            },
        ]
        assert post_data["media"] == expected_media
        assert post_data["profile"]["avatar_artifact_id"] == _hex32(200)
        assert (
            post_data["profile"]["avatar_url"]
            == f"/artifacts/api/files/{_hex32(200)}/raw"
        )

        # Feed and permalink preserve exact media ordering and raw_url shape.
        listed = client.get("/timeline/api/posts?limit=1").json()
        assert listed["posts"][0]["media"] == expected_media
        detail = client.get(f"/timeline/api/posts/{post_data['id']}").json()
        assert detail["post"]["media"] == expected_media

        # Reject invalid media counts, duplicates, missing/invalid alt, bad artifact ids, extra keys.
        invalid_media_payloads = [
            {
                "profile": "alpha",
                "body": "too many",
                "media": [
                    {"artifact_id": mid, "alt": f"img {idx}"}
                    for idx, mid in enumerate(media_ids)
                ],
            },
            {
                "profile": "alpha",
                "body": "dup",
                "media": [
                    {"artifact_id": media_ids[0], "alt": "first"},
                    {"artifact_id": media_ids[0], "alt": "duplicate"},
                ],
            },
            {
                "profile": "alpha",
                "body": "missing alt",
                "media": [{"artifact_id": media_ids[0]}],
            },
            {
                "profile": "alpha",
                "body": "empty alt",
                "media": [{"artifact_id": media_ids[0], "alt": ""}],
            },
            {
                "profile": "alpha",
                "body": "blank alt",
                "media": [{"artifact_id": media_ids[0], "alt": "   \n\t  "}],
            },
            {
                "profile": "alpha",
                "body": "long alt",
                "media": [{"artifact_id": media_ids[0], "alt": "a" * 501}],
            },
            {
                "profile": "alpha",
                "body": "control alt",
                "media": [{"artifact_id": media_ids[0], "alt": "bad\x1b[31malt"}],
            },
            {
                "profile": "alpha",
                "body": "bidi alt",
                "media": [{"artifact_id": media_ids[0], "alt": "bad\u202ealt"}],
            },
            {
                "profile": "alpha",
                "body": "upper id",
                "media": [{"artifact_id": "A" * 32, "alt": "ok"}],
            },
            {
                "profile": "alpha",
                "body": "short id",
                "media": [{"artifact_id": "abc", "alt": "ok"}],
            },
            {
                "profile": "alpha",
                "body": "extra key",
                "media": [
                    {
                        "artifact_id": media_ids[0],
                        "alt": "ok",
                        "raw_url": f"/artifacts/api/files/{media_ids[0]}/raw",
                    }
                ],
            },
        ]
        for payload in invalid_media_payloads:
            bad = client.post("/timeline/api/posts", json=payload)
            assert bad.status_code == 422, f"expected 422 for {payload}"
            assert bad.json()["code"] == "invalid_request"
            assert bad.headers["cache-control"] == "no-store"

        # Atomic rollback when post_media insert fails mid-write.
        with closing(connect("timeline")) as db:
            db.execute(
                "CREATE TRIGGER fail_second_media BEFORE INSERT ON post_media "
                "WHEN NEW.position = 1 BEGIN SELECT RAISE(ABORT, 'injected media failure'); END"
            )
            db.commit()

        failed = client.post(
            "/timeline/api/posts",
            json={
                "profile": "alpha",
                "body": "rollback media write",
                "media": [
                    {"artifact_id": media_ids[0], "alt": "one"},
                    {"artifact_id": media_ids[1], "alt": "two"},
                ],
            },
        )
        assert failed.status_code == 500
        assert failed.headers["cache-control"] == "no-store"

    with closing(connect("timeline")) as db:
        assert db.execute("SELECT count(1) FROM posts").fetchone()[0] == 2
        assert db.execute("SELECT count(1) FROM post_media").fetchone()[0] == 4
        events = db.execute("SELECT metadata_json FROM activity_events").fetchall()
        assert len(events) == 2
        for row in events:
            assert alt_canary not in row["metadata_json"]
            assert media_ids[0] not in row["metadata_json"]

    log_text = (log_dir() / "timeline.log").read_text(encoding="utf-8")
    assert alt_canary not in log_text
    assert emoji_alt_500 not in log_text


def test_post_create_idempotency_accept_then_retry_and_normalized_replay():
    key = _hex32(9001)
    minimal_key = _hex32(9002)
    media_ids = [_hex32(9101), _hex32(9102)]
    headers = {
        "X-Neenmachine-Author": "media",
        "Tailscale-User-Login": "operator@example.invalid",
    }

    with TestClient(app) as client:
        assert (
            client.put(
                "/timeline/api/profiles/neenmachine",
                json={"display_name": "Neenmachine"},
            ).status_code
            == 201
        )
        parent = client.post(
            "/timeline/api/posts",
            json={"profile": "neenmachine", "body": "parent post"},
        )
        assert parent.status_code == 201
        parent_id = parent.json()["id"]

        first = client.post(
            "/timeline/api/posts",
            json={
                "profile": "neenmachine",
                "body": "  added Fixture One (2024)\r\nto the library  ",
                "links": [
                    "https://example.invalid/one",
                    "https://example.invalid/two",
                ],
                "media": [
                    {"artifact_id": media_ids[0], "alt": "  first\r\nposter  "},
                    {"artifact_id": media_ids[1], "alt": "second poster"},
                ],
                "reply_to": parent_id,
                "idempotency_key": key,
            },
            headers=headers,
        )
        assert first.status_code == 201
        assert first.headers["cache-control"] == "no-store"
        created_post = first.json()
        assert created_post["id"] == key
        assert created_post["body"] == "added Fixture One (2024)\nto the library"

        # Exact retry after ambiguous network failure returns 200 with identical post and no duplicate event.
        retry = client.post(
            "/timeline/api/posts",
            json={
                "profile": "neenmachine",
                "body": "  added Fixture One (2024)\r\nto the library  ",
                "links": [
                    "https://example.invalid/one",
                    "https://example.invalid/two",
                ],
                "media": [
                    {"artifact_id": media_ids[0], "alt": "  first\r\nposter  "},
                    {"artifact_id": media_ids[1], "alt": "second poster"},
                ],
                "reply_to": parent_id,
                "idempotency_key": key,
            },
            headers=headers,
        )
        assert retry.status_code == 200
        assert retry.headers["cache-control"] == "no-store"
        assert retry.json() == created_post

        # Retry with different raw formatting that normalizes identically also replays with 200.
        normalized_retry = client.post(
            "/timeline/api/posts",
            json={
                "profile": "neenmachine",
                "body": "added Fixture One (2024)\nto the library",
                "links": [
                    "https://example.invalid/one",
                    "https://example.invalid/two",
                ],
                "media": [
                    {"artifact_id": media_ids[0], "alt": "first\nposter"},
                    {"artifact_id": media_ids[1], "alt": "  second poster  "},
                ],
                "reply_to": parent_id,
                "idempotency_key": key,
            },
            headers={
                "X-Neenmachine-Author": "  media  ",
                "Tailscale-User-Login": "operator@example.invalid",
            },
        )
        assert normalized_retry.status_code == 200
        assert normalized_retry.headers["cache-control"] == "no-store"
        assert normalized_retry.json() == created_post

        # Omitted optional fields match explicit empty/null fields on retry.
        minimal_first = client.post(
            "/timeline/api/posts",
            json={
                "profile": "neenmachine",
                "body": "minimal keyed post",
                "idempotency_key": minimal_key,
            },
            headers=headers,
        )
        assert minimal_first.status_code == 201
        assert minimal_first.json()["id"] == minimal_key

        minimal_retry = client.post(
            "/timeline/api/posts",
            json={
                "profile": "neenmachine",
                "body": "minimal keyed post",
                "links": [],
                "media": [],
                "reply_to": None,
                "idempotency_key": minimal_key,
            },
            headers=headers,
        )
        assert minimal_retry.status_code == 200
        assert minimal_retry.json() == minimal_first.json()

        events = client.get("/timeline/api/events").json()["events"]
        assert [e["object_id"] for e in events] == [parent_id, key, minimal_key]

    with closing(connect("timeline")) as db:
        assert db.execute("SELECT count(1) FROM posts").fetchone()[0] == 3
        assert db.execute("SELECT count(1) FROM activity_events").fetchone()[0] == 3
        assert storage._schema(db) == storage._expected_v1_schema()


def test_post_create_idempotency_conflicts_on_any_field_order_or_author_mismatch():
    key = _hex32(9201)
    media_ids = [_hex32(9211), _hex32(9212), _hex32(9213)]
    body_canary = "BODY_CANARY_IDEMPOTENCY_9201"
    alt_canary = "ALT_CANARY_IDEMPOTENCY_9201"
    login_canary = "login-canary-9201@example.invalid"
    base_headers = {
        "X-Neenmachine-Author": "media",
        "Tailscale-User-Login": login_canary,
    }

    with TestClient(app) as client:
        for handle in ("alpha", "beta"):
            assert (
                client.put(
                    f"/timeline/api/profiles/{handle}",
                    json={"display_name": handle.title()},
                ).status_code
                == 201
            )
        parent_a = client.post(
            "/timeline/api/posts",
            json={"profile": "alpha", "body": "parent a"},
        ).json()["id"]
        parent_b = client.post(
            "/timeline/api/posts",
            json={"profile": "alpha", "body": "parent b"},
        ).json()["id"]

        base_payload = {
            "profile": "alpha",
            "body": body_canary,
            "links": [
                "https://example.invalid/a",
                "https://example.invalid/b",
            ],
            "media": [
                {"artifact_id": media_ids[0], "alt": alt_canary},
                {"artifact_id": media_ids[1], "alt": "second"},
            ],
            "reply_to": parent_a,
            "idempotency_key": key,
        }
        created = client.post(
            "/timeline/api/posts",
            json=base_payload,
            headers=base_headers,
        )
        assert created.status_code == 201
        original_post = created.json()

        conflict_cases: list[tuple[str, dict, dict[str, str]]] = [
            ("different_profile", {**base_payload, "profile": "beta"}, base_headers),
            ("missing_profile", {**base_payload, "profile": "ghost"}, base_headers),
            ("different_body", {**base_payload, "body": "changed body"}, base_headers),
            ("reply_removed", {**base_payload, "reply_to": None}, base_headers),
            ("different_reply", {**base_payload, "reply_to": parent_b}, base_headers),
            ("self_reply", {**base_payload, "reply_to": key}, base_headers),
            (
                "reordered_links",
                {
                    **base_payload,
                    "links": [
                        "https://example.invalid/b",
                        "https://example.invalid/a",
                    ],
                },
                base_headers,
            ),
            (
                "fewer_links",
                {**base_payload, "links": ["https://example.invalid/a"]},
                base_headers,
            ),
            (
                "reordered_media",
                {
                    **base_payload,
                    "media": [
                        {"artifact_id": media_ids[1], "alt": "second"},
                        {"artifact_id": media_ids[0], "alt": alt_canary},
                    ],
                },
                base_headers,
            ),
            (
                "different_media_alt",
                {
                    **base_payload,
                    "media": [
                        {"artifact_id": media_ids[0], "alt": "changed alt"},
                        {"artifact_id": media_ids[1], "alt": "second"},
                    ],
                },
                base_headers,
            ),
            (
                "different_media_artifact",
                {
                    **base_payload,
                    "media": [
                        {"artifact_id": media_ids[2], "alt": alt_canary},
                        {"artifact_id": media_ids[1], "alt": "second"},
                    ],
                },
                base_headers,
            ),
            (
                "different_author_claim",
                base_payload,
                {
                    "X-Neenmachine-Author": "other_service",
                    "Tailscale-User-Login": login_canary,
                },
            ),
            (
                "missing_author_claim",
                base_payload,
                {"Tailscale-User-Login": login_canary},
            ),
            (
                "different_author_login",
                base_payload,
                {
                    "X-Neenmachine-Author": "media",
                    "Tailscale-User-Login": "different@example.invalid",
                },
            ),
            (
                "missing_author_login",
                base_payload,
                {"X-Neenmachine-Author": "media"},
            ),
            (
                "no_auth_headers",
                base_payload,
                {},
            ),
        ]

        for label, payload, headers in conflict_cases:
            resp = client.post("/timeline/api/posts", json=payload, headers=headers)
            assert resp.status_code == 409, (label, resp.status_code, resp.text)
            assert resp.headers["cache-control"] == "no-store"
            body = resp.json()
            assert body["code"] == "idempotency_conflict", (label, body)
            assert "current" not in body
            for canary in (body_canary, alt_canary, login_canary, key):
                assert canary not in resp.text

        # Original post remains unchanged and no duplicate posts/events were written.
        fetched = client.get(f"/timeline/api/posts/{key}")
        assert fetched.status_code == 200
        assert fetched.json()["post"] == original_post

    with closing(connect("timeline")) as db:
        assert db.execute("SELECT count(1) FROM posts").fetchone()[0] == 3
        assert db.execute("SELECT count(1) FROM activity_events").fetchone()[0] == 3

    log_text = (log_dir() / "timeline.log").read_text(encoding="utf-8")
    assert body_canary not in log_text
    assert alt_canary not in log_text
    assert login_canary not in log_text


def test_post_create_idempotency_validation_and_unkeyed_behavior_unchanged():
    with TestClient(app) as client:
        assert (
            client.put(
                "/timeline/api/profiles/alpha",
                json={"display_name": "Alpha"},
            ).status_code
            == 201
        )

        # Unkeyed requests keep 201 + distinct random IDs and separate activity events.
        first_unkeyed = client.post(
            "/timeline/api/posts",
            json={"profile": "alpha", "body": "same body unkeyed"},
        )
        second_unkeyed = client.post(
            "/timeline/api/posts",
            json={"profile": "alpha", "body": "same body unkeyed"},
        )
        third_null_key = client.post(
            "/timeline/api/posts",
            json={
                "profile": "alpha",
                "body": "same body unkeyed",
                "idempotency_key": None,
            },
        )
        assert first_unkeyed.status_code == 201
        assert second_unkeyed.status_code == 201
        assert third_null_key.status_code == 201
        ids = {
            first_unkeyed.json()["id"],
            second_unkeyed.json()["id"],
            third_null_key.json()["id"],
        }
        assert len(ids) == 3

        # Invalid idempotency_key values fail closed with 422 without echoing key material.
        bad_canary = "INVALID_KEY_CANARY_9301"
        for bad_key in (
            "",
            "abc",
            "a" * 31,
            "a" * 33,
            "A" * 32,
            "g" * 32,
            f" {_hex32(1)}",
            f"{_hex32(1)} ",
            bad_canary,
            12345,
        ):
            bad = client.post(
                "/timeline/api/posts",
                json={
                    "profile": "alpha",
                    "body": "bad key",
                    "idempotency_key": bad_key,
                },
            )
            assert bad.status_code == 422, (bad_key, bad.status_code, bad.text)
            assert bad.headers["cache-control"] == "no-store"
            assert bad.json()["code"] == "invalid_request"
            assert bad_canary not in bad.text

        # New key with missing profile or missing reply_to (including self-reply) returns 404.
        missing_profile = client.post(
            "/timeline/api/posts",
            json={
                "profile": "ghost",
                "body": "no profile",
                "idempotency_key": _hex32(9302),
            },
        )
        assert missing_profile.status_code == 404
        assert missing_profile.json()["code"] == "profile_not_found"

        self_key = _hex32(9303)
        missing_reply = client.post(
            "/timeline/api/posts",
            json={
                "profile": "alpha",
                "body": "self reply",
                "reply_to": self_key,
                "idempotency_key": self_key,
            },
        )
        assert missing_reply.status_code == 404
        assert missing_reply.json()["code"] == "post_not_found"

    with closing(connect("timeline")) as db:
        assert db.execute("SELECT count(1) FROM posts").fetchone()[0] == 3
        assert db.execute("SELECT count(1) FROM activity_events").fetchone()[0] == 3


def test_post_create_idempotency_concurrent_same_key_creates_once_and_replays_once(
    monkeypatch,
):
    key = _hex32(9401)
    media_id = _hex32(9402)
    headers = {
        "X-Neenmachine-Author": "media",
        "Tailscale-User-Login": "operator@example.invalid",
    }
    payload = {
        "profile": "alpha",
        "body": "concurrent keyed post",
        "links": ["https://example.invalid/concurrent"],
        "media": [{"artifact_id": media_id, "alt": "concurrent poster"}],
        "idempotency_key": key,
    }

    with TestClient(app) as client:
        assert (
            client.put(
                "/timeline/api/profiles/alpha",
                json={"display_name": "Alpha"},
            ).status_code
            == 201
        )

    barrier = Barrier(2, timeout=5)
    real_transaction = storage._transaction

    @contextmanager
    def synchronized_transaction(*, write: bool = False):
        if write:
            barrier.wait()
        with real_transaction(write=write) as db:
            yield db

    def submit(_index: int) -> tuple[int, dict]:
        worker_client = TestClient(app)
        resp = worker_client.post("/timeline/api/posts", json=payload, headers=headers)
        assert resp.headers["cache-control"] == "no-store"
        return resp.status_code, resp.json()

    with monkeypatch.context() as patch:
        patch.setattr(storage, "_transaction", synchronized_transaction)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, range(2)))

    assert sorted(status for status, _ in results) == [200, 201]
    assert results[0][1] == results[1][1]
    assert results[0][1]["id"] == key

    with closing(connect("timeline")) as db:
        assert db.execute("SELECT count(1) FROM posts").fetchone()[0] == 1
        assert db.execute("SELECT count(1) FROM post_links").fetchone()[0] == 1
        assert db.execute("SELECT count(1) FROM post_media").fetchone()[0] == 1
        assert db.execute("SELECT count(1) FROM activity_events").fetchone()[0] == 1
