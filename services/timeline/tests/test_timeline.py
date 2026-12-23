"""Focused tests for NM-289 slice 1 timeline schema, read models, pagination, and permalink."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from nm_core import runs
from nm_core.config import log_dir
from nm_core.db import DatabaseBusy, connect
from nm_svc_timeline import storage
from nm_svc_timeline.app import app
from nm_svc_timeline.model import (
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

        # Slice 1 exposes no profile/post mutation or outbox feed routes.
        assert client.post("/timeline/api/posts").status_code == 405
        assert client.put("/timeline/api/profiles/alpha").status_code == 405
        assert client.get("/timeline/api/events").status_code == 404

        def busy():
            raise DatabaseBusy("database is busy; retry shortly.")

        monkeypatch.setattr(storage, "list_profiles", busy)
        resp = client.get("/timeline/api/profiles")
        assert resp.status_code == 503
        assert resp.headers["retry-after"] == "1"
        assert resp.headers["cache-control"] == "no-store"
        assert resp.json()["code"] == "database_busy"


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
