import asyncio
import json
import re
import sqlite3
from contextlib import closing
from io import BytesIO
from threading import Event
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from nm_core.pages import PAGES_DISPATCH
from nm_svc_artifacts import app as artifacts_app
from nm_svc_artifacts import page_notes
from nm_svc_artifacts.pages import PagePublisher
from nm_svc_artifacts.storage import (
    MAX_ACTIVITY_METADATA_BYTES,
    ActivityAuthor,
    InvalidActivityEvent,
    Storage,
    append_activity_event,
    encode_activity_metadata,
)

_FILES = "/artifacts/api/files"
_FOLDERS = "/artifacts/api/folders"
_PAGES = "/artifacts/api/pages"
_NOTES = "/artifacts/api/page-notes"
_EVENTS = "/artifacts/api/events"
_ORIGIN = "https://pages.test:10000"
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_STAMP_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z"
)
_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc```\x00\x00\x00\x04\x00\x01\xf6\x178U"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_PAGES_ORIGIN", _ORIGIN)
    monkeypatch.delenv("NM_ARTIFACTS_DIR", raising=False)
    return tmp_path


@pytest.fixture
def client(env):
    with TestClient(artifacts_app.app, raise_server_exceptions=False) as client:
        yield client


def page_zip(*entries):
    buf = BytesIO()
    with ZipFile(buf, "w") as archive:
        for path, body in entries:
            archive.writestr(path, body)
    return ("bundle.zip", buf.getvalue())


def manifest(**fields):
    return json.dumps({"schema": 1, **fields}).encode("utf-8")


def feed(client, **params):
    response = client.get(_EVENTS, params=params)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {"events", "next_after", "has_more"}
    return body


def context(client, event_id, headers=None):
    response = client.get(f"{_EVENTS}/{event_id}/context", headers=headers or {})
    return response


def assert_canonical_event(event):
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
    assert type(event["id"]) is int and 1 <= event["id"] <= 2**63 - 1
    assert re.fullmatch(r"[0-9a-f]{32}", event["object_id"])
    assert len(event["occurred_at"]) == 27 and _STAMP_RE.fullmatch(event["occurred_at"])
    author = event["author"]
    if author is not None:
        assert set(author) == {"name", "login"}
        assert isinstance(author["name"], str) and 1 <= len(author["name"]) <= 100
        assert len(author["name"].encode("utf-8")) <= 400
        if author["login"] is not None:
            assert isinstance(author["login"], str) and 1 <= len(author["login"]) <= 320
            assert len(author["login"].encode("utf-8")) <= 1280


def test_schema_has_no_indexes_no_fks_and_enforces_check_constraints(env):
    with TestClient(artifacts_app.app):
        pass
    with closing(sqlite3.connect(env / "artifacts" / "artifacts.db")) as db:
        cols = [row[1] for row in db.execute("PRAGMA table_info(activity_events)")]
        assert cols == [
            "id",
            "kind",
            "object_id",
            "event_title",
            "author_name",
            "author_login",
            "occurred_at",
            "metadata_json",
        ]
        assert db.execute("PRAGMA index_list(activity_events)").fetchall() == []
        assert db.execute("PRAGMA foreign_key_list(activity_events)").fetchall() == []

        valid_id = "0" * 32
        valid_meta = '{"object_title":"t","version":1}'
        valid_ts = "2026-12-22T12:34:56.123456Z"
        insert = """INSERT INTO activity_events
            (kind, object_id, event_title, author_name, author_login, occurred_at, metadata_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)"""

        # Unknown kind rejected.
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                insert,
                ("board_created", valid_id, "t", None, None, valid_ts, valid_meta),
            )
        # Uppercase or wrong-length object_id rejected.
        for bad_id in ("A" * 32, "a" * 31, "a" * 33, "g" * 32):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(
                    insert,
                    ("page_published", bad_id, "t", None, None, valid_ts, valid_meta),
                )
        # (author_name=NULL, author_login!=NULL) rejected.
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                insert,
                (
                    "page_published",
                    valid_id,
                    "t",
                    None,
                    "alice@example.org",
                    valid_ts,
                    valid_meta,
                ),
            )
        # Metadata UTF-8 BLOB byte bound enforced even when character count <= 20480.
        over_ascii = "a" * (MAX_ACTIVITY_METADATA_BYTES + 1)
        over_multibyte = "😀" * (MAX_ACTIVITY_METADATA_BYTES // 4 + 1)
        assert len(over_multibyte) < MAX_ACTIVITY_METADATA_BYTES
        assert len(over_multibyte.encode("utf-8")) > MAX_ACTIVITY_METADATA_BYTES
        for oversized in (over_ascii, over_multibyte):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(
                    insert,
                    ("page_published", valid_id, "t", None, None, valid_ts, oversized),
                )
        # Exact 20480 UTF-8 bytes allowed.
        db.execute(
            insert,
            (
                "page_published",
                valid_id,
                "t",
                None,
                None,
                valid_ts,
                "a" * MAX_ACTIVITY_METADATA_BYTES,
            ),
        )
        db.rollback()


def test_all_four_page_mutations_emit_exact_wire_and_context_shapes(client):
    assert feed(client) == {"events": [], "next_after": 0, "has_more": False}

    # 1. Publish with cover, full metadata, and author claim + login.
    bundle_v1 = page_zip(
        ("index.html", b"<h1>Release notes</h1>"),
        ("cover.png", _PNG),
        (
            "page.json",
            manifest(
                title="Release Notes",
                subtitle="v1 overview",
                kind="report",
                cover="cover.png",
                tags=["release", "notes"],
                duration_sec=120,
                reading_time_min=4,
                author="Doc Author",
                source_ticket="NM-235",
                series={"slug": "releases", "title": "Releases", "position": 1},
            ),
        ),
    )
    created = client.post(
        _PAGES,
        files={"file": bundle_v1},
        headers={
            "X-Neenmachine-Author": "agent",
            "Tailscale-User-Login": "henry@example.org",
        },
    )
    assert created.status_code == 201, created.text
    page = created.json()
    page_id = page["id"]

    # 2. Replace (update) with renamed page.json title and claim-only author.
    bundle_v2 = page_zip(
        ("index.html", b"<h1>Release notes v2</h1>"),
        ("page.json", manifest(title="Release Notes v2", kind="explainer")),
    )
    updated = client.put(
        f"{_PAGES}/{page_id}",
        files={"file": bundle_v2},
        data={"note": "expanded summary"},
        headers={"X-Neenmachine-Author": "zeta/editor"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["version"] == 2

    # 3. Restore v1 as v3 with login-only author.
    restored = client.post(
        f"{_PAGES}/{page_id}/versions/1/restore",
        json={"note": "revert to v1", "if_current": 2},
        headers={"Tailscale-User-Login": "henry@example.org"},
    )
    assert restored.status_code == 200, restored.text
    restored_page = restored.json()
    assert restored_page["version"] == 3

    # 4. Create note on v2 with anonymous author (null).
    noted = client.post(
        _NOTES,
        json={
            "page_id": page_id,
            "body": "  check line 1\r\n\tindent\u200b  ",
            "version": 2,
        },
    )
    assert noted.status_code == 201, noted.text
    note = noted.json()

    page_feed = feed(client)
    events = page_feed["events"]
    assert len(events) == 4
    assert [e["id"] for e in events] == [1, 2, 3, 4]
    assert page_feed["next_after"] == 4
    assert page_feed["has_more"] is False
    for event in events:
        assert_canonical_event(event)
        assert event["object_id"] == page_id

    assert (
        events[0]["kind"],
        events[0]["event_title"],
        events[0]["author"],
        events[0]["metadata"],
    ) == (
        "page_published",
        "published Release Notes",
        {"name": "agent", "login": "henry@example.org"},
        {"version": 1, "object_title": "Release Notes"},
    )
    assert (
        events[1]["kind"],
        events[1]["event_title"],
        events[1]["author"],
        events[1]["metadata"],
    ) == (
        "page_updated",
        "updated Release Notes v2",
        {"name": "zeta/editor", "login": None},
        {"version": 2, "object_title": "Release Notes v2"},
    )
    assert (
        events[2]["kind"],
        events[2]["event_title"],
        events[2]["author"],
        events[2]["metadata"],
    ) == (
        "page_restored",
        "restored Release Notes from version 1",
        {"name": "henry@example.org", "login": "henry@example.org"},
        {"version": 3, "restored_from": 1, "object_title": "Release Notes"},
    )
    assert (
        events[3]["kind"],
        events[3]["event_title"],
        events[3]["author"],
        events[3]["metadata"],
    ) == (
        "page_noted",
        "noted Release Notes",
        None,
        {
            "version": 2,
            "note_id": note["id"],
            "object_title": "Release Notes",
            "body": "check line 1\n\tindent",
        },
    )

    # Context for each of the four events reflects current live page and exact change shape.
    expected_live_page = {
        "id": page_id,
        "title": "Release Notes",
        "subtitle": "v1 overview",
        "kind": "report",
        "cover_url": restored_page["cover_url"],
        "tags": ["release", "notes"],
        "duration_sec": 120,
        "reading_time_min": 4,
        "author": "Doc Author",
        "series": {"slug": "releases", "title": "Releases", "position": 1},
        "version": 3,
        "updated_at": restored_page["updated_at"],
        "url": f"{_ORIGIN}/p/{page_id}/",
    }
    expected_changes = [
        {"type": "published", "version": 1, "object_title": "Release Notes"},
        {"type": "updated", "version": 2, "object_title": "Release Notes v2"},
        {
            "type": "restored",
            "version": 3,
            "restored_from": 1,
            "object_title": "Release Notes",
        },
        {
            "type": "noted",
            "version": 2,
            "object_title": "Release Notes",
            "note_id": note["id"],
            "body": "check line 1\n\tindent",
            "live": True,
            "resolved": False,
        },
    ]
    for event, expected_change in zip(events, expected_changes, strict=True):
        resp = context(client, event["id"])
        assert resp.status_code == 200, resp.text
        assert resp.headers["cache-control"] == "no-store"
        assert not _TOKEN.search(resp.text)
        assert "/s/" not in resp.text
        assert resp.json() == {
            "type": "page_live",
            "event": event,
            "page": expected_live_page,
            "change": expected_change,
        }
        assert set(resp.json()["page"]) == {
            "id",
            "title",
            "subtitle",
            "kind",
            "cover_url",
            "tags",
            "duration_sec",
            "reading_time_min",
            "author",
            "series",
            "version",
            "updated_at",
            "url",
        }

    # Note resolve -> reopen -> delete updates live/resolved without changing body or emitting events.
    assert (
        client.patch(f"{_NOTES}/{note['id']}", json={"resolved": True}).status_code
        == 200
    )
    resolved_ctx = context(client, 4).json()
    assert resolved_ctx["type"] == "page_live"
    assert resolved_ctx["change"]["live"] is True
    assert resolved_ctx["change"]["resolved"] is True
    assert resolved_ctx["change"]["body"] == "check line 1\n\tindent"

    assert (
        client.patch(f"{_NOTES}/{note['id']}", json={"resolved": False}).status_code
        == 200
    )
    reopened_ctx = context(client, 4).json()
    assert reopened_ctx["change"]["live"] is True
    assert reopened_ctx["change"]["resolved"] is False

    assert client.delete(f"{_NOTES}/{note['id']}").status_code == 204
    deleted_note_ctx = context(client, 4).json()
    assert deleted_note_ctx["type"] == "page_live"
    assert deleted_note_ctx["page"] == expected_live_page
    assert deleted_note_ctx["change"] == {
        "type": "noted",
        "version": 2,
        "object_title": "Release Notes",
        "note_id": note["id"],
        "body": "check line 1\n\tindent",
        "live": False,
        "resolved": None,
    }

    # Revoking the page keeps every event readable as HTTP 200 page_revoked with page=null.
    assert client.delete(f"{_PAGES}/{page_id}").status_code == 204
    for event, expected_change in zip(events, expected_changes, strict=True):
        if event["kind"] == "page_noted":
            expected_change = expected_change | {"live": False, "resolved": None}
        resp = context(client, event["id"])
        assert resp.status_code == 200, resp.text
        assert resp.json() == {
            "type": "page_revoked",
            "event": event,
            "page": None,
            "change": expected_change,
        }

    # None of resolve, reopen, delete note, or revoke emitted an event.
    assert [e["id"] for e in feed(client)["events"]] == [1, 2, 3, 4]


def test_excluded_mutations_emit_zero_events(client):
    # Artifact and folder CRUD emit no page activity events.
    folder_id = client.post(_FOLDERS, json={"name": "docs"}).json()["id"]
    assert (
        client.patch(f"{_FOLDERS}/{folder_id}", json={"name": "guides"}).status_code
        == 200
    )
    uploaded = client.post(
        _FILES, files={"file": ("index.html", b"<h1>artifact</h1>")}
    ).json()
    assert (
        client.patch(
            f"{_FILES}/{uploaded['id']}", json={"folder_id": folder_id}
        ).status_code
        == 200
    )
    assert feed(client)["events"] == []

    # Publish from folder (1), update from artifact (2), add note (3).
    page_id = client.post(
        f"{_PAGES}/from-folder", json={"folder_id": folder_id}
    ).json()["id"]
    assert (
        client.put(
            f"{_PAGES}/{page_id}/from-artifact", json={"artifact_id": uploaded["id"]}
        ).status_code
        == 200
    )
    note_id = client.post(_NOTES, json={"page_id": page_id, "body": "a note"}).json()[
        "id"
    ]
    assert [e["kind"] for e in feed(client)["events"]] == [
        "page_published",
        "page_updated",
        "page_noted",
    ]

    # Excluded mutations: reading state writes, note resolve/reopen/delete,
    # version delete, page revoke, artifact/folder trash/restore/purge.
    assert client.patch(f"{_PAGES}/{page_id}", json={"opened": True}).status_code == 200
    assert client.patch(f"{_PAGES}/{page_id}", json={"done": True}).status_code == 200
    assert (
        client.patch(
            f"{_PAGES}/{page_id}",
            json={"progress": {"media": {"v1": 12.5}, "section": "intro"}},
        ).status_code
        == 200
    )
    assert (
        client.patch(f"{_NOTES}/{note_id}", json={"resolved": True}).status_code == 200
    )
    assert (
        client.patch(f"{_NOTES}/{note_id}", json={"resolved": False}).status_code == 200
    )
    assert client.delete(f"{_NOTES}/{note_id}").status_code == 204
    assert client.delete(f"{_PAGES}/{page_id}/versions/1").status_code == 204
    assert client.delete(f"{_PAGES}/{page_id}").status_code == 204

    trashed = client.delete(f"{_FOLDERS}/{folder_id}").json()
    assert (
        client.post(f"/artifacts/api/trash/{trashed['id']}/restore").status_code == 200
    )
    trashed_again = client.delete(f"{_FOLDERS}/{folder_id}").json()
    assert (
        client.delete(f"/artifacts/api/trash/{trashed_again['id']}").status_code == 204
    )

    assert [e["id"] for e in feed(client)["events"]] == [1, 2, 3]


def test_feed_pagination_replay_and_cursor_validation(client):
    p = client.post(_PAGES, files={"file": ("p.html", b"v1")}).json()["id"]
    for i in range(2, 6):
        assert (
            client.put(
                f"{_PAGES}/{p}", files={"file": ("p.html", f"v{i}".encode())}
            ).status_code
            == 200
        )
    for i in range(3):
        assert (
            client.post(_NOTES, json={"page_id": p, "body": f"note {i}"}).status_code
            == 201
        )

    # Walk all 8 events with limit=3.
    seen, after, pages_read = [], 0, 0
    while True:
        page_ = feed(client, after=str(after), limit=3)
        pages_read += 1
        ids = [e["id"] for e in page_["events"]]
        assert ids == sorted(ids)
        assert all(i > after for i in ids)
        seen.extend(ids)
        after = page_["next_after"]
        if not page_["has_more"]:
            break
    assert pages_read == 3
    assert seen == [1, 2, 3, 4, 5, 6, 7, 8]

    # Exact boundary page where count == limit has has_more=False.
    exact = feed(client, after="4", limit=4)
    assert [e["id"] for e in exact["events"]] == [5, 6, 7, 8]
    assert exact["next_after"] == 8
    assert exact["has_more"] is False

    # Empty page preserves input cursor.
    assert feed(client, after="8") == {"events": [], "next_after": 8, "has_more": False}
    assert feed(client, after=str(2**63 - 1)) == {
        "events": [],
        "next_after": 2**63 - 1,
        "has_more": False,
    }

    # Replay from an earlier cursor returns identical immutable events.
    replay = feed(client, after="2", limit=2)
    assert [e["id"] for e in replay["events"]] == [3, 4]
    assert replay["next_after"] == 4
    assert replay["has_more"] is True

    # Invalid cursors and limits rejected with 422.
    for bad_after in (
        "",
        "00",
        "01",
        "+1",
        "-1",
        " 1",
        "1 ",
        "abc",
        "1.0",
        str(2**63),
        "99999999999999999999",
    ):
        resp = client.get(_EVENTS, params={"after": bad_after})
        assert resp.status_code == 422, (bad_after, resp.status_code, resp.text)

    for bad_limit in ("0", "-1", "201", "abc", "1.5", ""):
        resp = client.get(_EVENTS, params={"limit": bad_limit})
        assert resp.status_code == 422, (bad_limit, resp.status_code, resp.text)


def test_context_is_loopback_only_and_rejects_bad_or_unknown_ids(client):
    p = client.post(_PAGES, files={"file": ("p.html", b"hello")}).json()["id"]
    assert p
    assert context(client, 1).status_code == 200

    # Forwarded requests from Caddy are rejected with 404.
    for header_name in ("X-Forwarded-Host", "x-forwarded-host"):
        resp = context(client, 1, headers={header_name: "machine.tailnet.ts.net"})
        assert resp.status_code == 404
    assert context(client, 1, headers={"X-Forwarded-Host": ""}).status_code == 404

    # Pages origin dispatch cannot reach events or context routes.
    assert client.get(_EVENTS, headers={PAGES_DISPATCH: "1"}).status_code == 404
    assert (
        client.get(f"{_EVENTS}/1/context", headers={PAGES_DISPATCH: "1"}).status_code
        == 404
    )

    # Unknown and malformed event ids return 404.
    for bad_id in ("0", "01", "-1", "+1", "abc", str(2**63), "999999"):
        assert context(client, bad_id).status_code == 404, bad_id


def test_overlong_cover_url_degrades_to_null_without_hiding_page_context(
    client, monkeypatch
):
    bundle = page_zip(
        ("index.html", b"<h1>Cover page</h1>"),
        ("cover.png", _PNG),
        (
            "page.json",
            manifest(title="Cover Page", subtitle="has cover", cover="cover.png"),
        ),
    )
    page = client.post(_PAGES, files={"file": bundle}).json()
    assert page["cover_url"] is not None

    # Exact 2048-byte URL is preserved.
    exact_2048 = "/artifacts/api/pages/" + "a" * (2048 - len("/artifacts/api/pages/"))
    assert len(exact_2048.encode("utf-8")) == 2048
    monkeypatch.setattr(artifacts_app, "page_cover_url", lambda _row: exact_2048)
    ok_ctx = context(client, 1)
    assert ok_ctx.status_code == 200
    assert ok_ctx.json()["page"]["cover_url"] == exact_2048

    # 2049 ASCII bytes -> null, rest of context intact.
    monkeypatch.setattr(artifacts_app, "page_cover_url", lambda _row: exact_2048 + "x")
    over_ascii = context(client, 1)
    assert over_ascii.status_code == 200
    body = over_ascii.json()
    assert body["type"] == "page_live"
    assert body["page"]["cover_url"] is None
    assert body["page"]["title"] == "Cover Page"
    assert body["page"]["subtitle"] == "has cover"
    assert body["page"]["url"] == f"{_ORIGIN}/p/{page['id']}/"
    assert body["change"] == {
        "type": "published",
        "version": 1,
        "object_title": "Cover Page",
    }

    # Multi-byte UTF-8 URL with <= 2048 chars but > 2048 UTF-8 bytes -> null.
    over_utf8 = "/c/" + "é" * 1024
    assert len(over_utf8) < 2048
    assert len(over_utf8.encode("utf-8")) > 2048
    monkeypatch.setattr(artifacts_app, "page_cover_url", lambda _row: over_utf8)
    over_mb = context(client, 1)
    assert over_mb.status_code == 200
    assert over_mb.json()["page"]["cover_url"] is None
    assert over_mb.json()["page"]["title"] == "Cover Page"


def test_worst_valid_unicode_note_commits_and_overlong_metadata_rejected_before_insert(
    client, env
):
    worst_title = "😀" * 200
    worst_body = "😀" * 4000
    page = client.post(
        _PAGES,
        data={"title": worst_title},
        files={"file": ("worst.html", b"<h1>worst</h1>")},
    )
    assert page.status_code == 201, page.text
    page_id = page.json()["id"]
    assert page.json()["title"] == worst_title

    noted = client.post(_NOTES, json={"page_id": page_id, "body": worst_body})
    assert noted.status_code == 201, noted.text
    note_id = noted.json()["id"]

    # Round-trips through feed and context intact.
    events = feed(client)["events"]
    assert len(events) == 2
    assert events[1]["kind"] == "page_noted"
    assert events[1]["event_title"] == f"noted {worst_title}"
    assert events[1]["metadata"] == {
        "version": 1,
        "note_id": note_id,
        "object_title": worst_title,
        "body": worst_body,
    }
    ctx = context(client, 2).json()
    assert ctx["change"]["body"] == worst_body
    assert ctx["change"]["object_title"] == worst_title

    # Quotes, backslashes, newlines, and tabs escape smaller than 4-byte scalars and round-trip.
    escaped_body = '"' * 1000 + "\\" * 1000 + "\n" * 1000 + "\t" * 999 + "x"
    assert len(escaped_body) == 4000
    escaped_note = client.post(_NOTES, json={"page_id": page_id, "body": escaped_body})
    assert escaped_note.status_code == 201, escaped_note.text
    assert feed(client)["events"][2]["metadata"]["body"] == escaped_body

    # Exact worst-case with max int32 version and max int64 note_id is exactly 16,880 bytes.
    with closing(sqlite3.connect(env / "artifacts" / "artifacts.db")) as db:
        db.row_factory = sqlite3.Row
        with db:
            eid = append_activity_event(
                db,
                kind="page_noted",
                object_id=page_id,
                object_title=worst_title,
                author=None,
                version=2**31 - 1,
                note_id=2**63 - 1,
                body=worst_body,
            )
        (raw_json,) = db.execute(
            "SELECT metadata_json FROM activity_events WHERE id = ?", (eid,)
        ).fetchone()
        assert len(raw_json.encode("utf-8")) == 16_880

        # Defensive over-20,480-byte fixture rejected before any DB insert.
        before_count = db.execute("SELECT count(*) FROM activity_events").fetchone()[0]
        with pytest.raises(InvalidActivityEvent, match="20480"):
            encode_activity_metadata({"body": "a" * MAX_ACTIVITY_METADATA_BYTES})
        with pytest.raises(InvalidActivityEvent, match="20480"):
            encode_activity_metadata(
                {"body": "😀" * (MAX_ACTIVITY_METADATA_BYTES // 4)}
            )
        assert (
            db.execute("SELECT count(*) FROM activity_events").fetchone()[0]
            == before_count
        )


def test_explicit_and_fallback_page_titles_and_author_bounds_reject_before_write(
    client,
):
    # Explicit title trimming works across multipart, from-artifact, and from-folder.
    art = client.post(_FILES, files={"file": ("index.html", b"<p>a</p>")}).json()
    folder_id = client.post(_FOLDERS, json={"name": "fld"}).json()["id"]
    assert (
        client.patch(f"{_FILES}/{art['id']}", json={"folder_id": folder_id}).status_code
        == 200
    )

    m = client.post(
        _PAGES, data={"title": "  Trimmed Title  "}, files={"file": ("p.html", b"x")}
    )
    assert m.status_code == 201 and m.json()["title"] == "Trimmed Title"
    a = client.post(
        f"{_PAGES}/from-artifact",
        json={"artifact_id": art["id"], "title": "  From Artifact  "},
    )
    assert a.status_code == 201 and a.json()["title"] == "From Artifact"
    f = client.post(
        f"{_PAGES}/from-folder",
        json={"folder_id": folder_id, "title": "  From Folder  "},
    )
    assert f.status_code == 201 and f.json()["title"] == "From Folder"

    # Fallback from a 240-char filename and from an HTML <title> ending on a space at col 200.
    long_name = "a" * 240 + ".html"
    long_file_page = client.post(_PAGES, files={"file": (long_name, b"<p>ok</p>")})
    assert long_file_page.status_code == 201, long_file_page.text
    assert long_file_page.json()["title"] == "a" * 200

    long_art = client.post(
        _FILES, files={"file": ("b" * 240 + ".html", b"<p>ok</p>")}
    ).json()
    long_art_page = client.post(
        f"{_PAGES}/from-artifact", json={"artifact_id": long_art["id"]}
    )
    assert long_art_page.status_code == 201, long_art_page.text
    assert long_art_page.json()["title"] == "b" * 200

    html_space_edge = f"<title>{'c' * 199} tail</title>".encode()
    space_page = client.post(_PAGES, files={"file": ("edge.html", html_space_edge)})
    assert space_page.status_code == 201, space_page.text
    assert space_page.json()["title"] == "c" * 199

    count_before = len(feed(client)["events"])
    pages_before = len(client.get(_PAGES).json())

    # Invalid explicit titles fail with 422 and write zero pages/events.
    for bad_title in (
        "",
        "   ",
        "x" * 201,
        "bad\x00null",
        "bad\u200bzero",
        "bad\nline",
    ):
        assert (
            client.post(
                _PAGES, data={"title": bad_title}, files={"file": ("p.html", b"x")}
            ).status_code
            == 422
        ), repr(bad_title)
        assert (
            client.post(
                f"{_PAGES}/from-artifact",
                json={"artifact_id": art["id"], "title": bad_title},
            ).status_code
            == 422
        ), repr(bad_title)
        assert (
            client.post(
                f"{_PAGES}/from-folder",
                json={"folder_id": folder_id, "title": bad_title},
            ).status_code
            == 422
        ), repr(bad_title)

    # Lone surrogate in JSON explicit title fails 422.
    surrogate_payload = json.dumps({"artifact_id": art["id"], "title": "bad\ud800"})
    assert (
        client.post(
            f"{_PAGES}/from-artifact",
            content=surrogate_payload,
            headers={"content-type": "application/json"},
        ).status_code
        == 422
    )

    # Unbounded/invalid Serve login fails mutation before any write (no truncation).
    page_id = m.json()["id"]
    for bad_headers in (
        # Login alone > 100 chars would exceed author.name's 100-char bound.
        {"Tailscale-User-Login": "u" * 101},
        # Login with claim > 320 chars exceeds author.login's 320-char bound.
        {"X-Neenmachine-Author": "agent", "Tailscale-User-Login": "u" * 321},
        # Whitespace-only or control-char login rejected.
        {"Tailscale-User-Login": "   "},
        {"X-Neenmachine-Author": "agent", "Tailscale-User-Login": "bad\tlogin"},
    ):
        assert (
            client.post(
                _PAGES, files={"file": ("p.html", b"x")}, headers=bad_headers
            ).status_code
            == 422
        ), bad_headers
        assert (
            client.put(
                f"{_PAGES}/{page_id}",
                files={"file": ("p.html", b"y")},
                headers=bad_headers,
            ).status_code
            == 422
        ), bad_headers
        assert (
            client.post(
                _NOTES,
                json={"page_id": page_id, "body": "note"},
                headers=bad_headers,
            ).status_code
            == 422
        ), bad_headers

    assert len(client.get(_PAGES).json()) == pages_before
    assert len(feed(client)["events"]) == count_before

    # Boundary-valid login (320 chars with valid claim) succeeds.
    ok_long_login = client.post(
        _PAGES,
        files={"file": ("ok.html", b"ok")},
        headers={"X-Neenmachine-Author": "agent", "Tailscale-User-Login": "u" * 320},
    )
    assert ok_long_login.status_code == 201, ok_long_login.text
    assert feed(client)["events"][-1]["author"] == {
        "name": "agent",
        "login": "u" * 320,
    }


def test_transaction_atomicity_rolls_back_domain_and_outbox_together(client, env):
    p1 = client.post(_PAGES, files={"file": ("one.html", b"v1")}).json()
    page_id = p1["id"]
    assert (
        client.put(
            f"{_PAGES}/{page_id}", files={"file": ("two.html", b"v2")}
        ).status_code
        == 200
    )
    assert [e["id"] for e in feed(client)["events"]] == [1, 2]

    # Failure cases (404, 409, 422) append zero events.
    assert (
        client.post(
            _PAGES, files={"file": ("bad.html", b"<base href='/'>")}
        ).status_code
        == 422
    )
    assert (
        client.put(f"{_PAGES}/missing", files={"file": ("x.html", b"x")}).status_code
        == 404
    )
    assert (
        client.post(f"{_PAGES}/{page_id}/versions/2/restore").status_code == 409
    )  # already current
    assert (
        client.post(
            f"{_PAGES}/{page_id}/versions/1/restore", json={"if_current": 1}
        ).status_code
        == 409
    )
    assert (
        client.post(_NOTES, json={"page_id": "missing", "body": "x"}).status_code == 404
    )
    assert (
        client.post(
            _NOTES, json={"page_id": page_id, "body": "x", "version": 9}
        ).status_code
        == 422
    )
    assert [e["id"] for e in feed(client)["events"]] == [1, 2]

    # Inject a failure during activity_events insert -> domain write must roll back too!
    with closing(sqlite3.connect(env / "artifacts" / "artifacts.db")) as db:
        db.executescript("""
            CREATE TRIGGER abort_outbox BEFORE INSERT ON activity_events
            BEGIN SELECT RAISE(ABORT, 'injected outbox failure'); END;
        """)

    # Create fails and leaves no new page.
    assert (
        client.post(_PAGES, files={"file": ("fail.html", b"fail")}).status_code == 500
    )
    assert len(client.get(_PAGES).json()) == 1
    # Replace fails and leaves page at v2.
    assert (
        client.put(
            f"{_PAGES}/{page_id}", files={"file": ("fail2.html", b"fail2")}
        ).status_code
        == 500
    )
    assert client.get(f"{_PAGES}/{page_id}").json()["version"] == 2
    # Restore fails and leaves page at v2.
    assert client.post(f"{_PAGES}/{page_id}/versions/1/restore").status_code == 500
    assert client.get(f"{_PAGES}/{page_id}").json()["version"] == 2
    # Note create fails and leaves zero notes.
    assert (
        client.post(
            _NOTES, json={"page_id": page_id, "body": "rolled back"}
        ).status_code
        == 500
    )
    assert client.get(_NOTES).json()["notes"] == []
    assert [e["id"] for e in feed(client)["events"]] == [1, 2]

    # Remove outbox abort trigger and instead inject a deferred commit failure AFTER outbox insert.
    with closing(sqlite3.connect(env / "artifacts" / "artifacts.db")) as db:
        db.executescript("""
            DROP TRIGGER abort_outbox;
            CREATE TABLE fail_commit (id REFERENCES page_snapshots(id) DEFERRABLE INITIALLY DEFERRED);
            CREATE TRIGGER fail_after_outbox AFTER INSERT ON activity_events
            BEGIN INSERT INTO fail_commit (id) VALUES ('missing'); END;
        """)

    assert (
        client.post(_PAGES, files={"file": ("fail3.html", b"fail3")}).status_code == 500
    )
    assert (
        client.post(
            _NOTES, json={"page_id": page_id, "body": "commit fail"}
        ).status_code
        == 500
    )
    assert len(client.get(_PAGES).json()) == 1
    assert client.get(_NOTES).json()["notes"] == []
    assert [e["id"] for e in feed(client)["events"]] == [1, 2]


def test_cancelled_publication_rolls_back_outbox_event(client, monkeypatch):
    page = client.post(_PAGES, files={"file": ("old.html", b"old")}).json()
    page_id = page["id"]
    assert len(feed(client)["events"]) == 1

    staged = Event()
    resume = Event()
    create_snapshot = PagePublisher._create_snapshot

    def pause_after_staging(*args):
        snapshot = create_snapshot(*args)
        staged.set()
        assert resume.wait(5)
        return snapshot

    monkeypatch.setattr(PagePublisher, "_create_snapshot", pause_after_staging)

    async def drive(method, request, body):
        sent_body = False
        messages = []

        async def receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": body, "more_body": False}
            assert await asyncio.to_thread(staged.wait, 5)
            asyncio.get_running_loop().call_soon(resume.set)
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)

        await asyncio.wait_for(
            artifacts_app.app(
                {
                    "type": "http",
                    "method": method,
                    "path": request.url.path,
                    "headers": [
                        (name.lower(), value) for name, value in request.headers.raw
                    ],
                    "query_string": b"",
                },
                receive,
                send,
            ),
            10,
        )
        return messages

    for method, path in (("POST", _PAGES), ("PUT", f"{_PAGES}/{page_id}")):
        staged.clear()
        resume.clear()
        request = client.build_request(
            method, path, files={"file": ("cancel.html", b"cancelled")}
        )
        body = request.read()
        try:
            messages = client.portal.call(drive, method, request, body)
        finally:
            resume.set()
        assert messages[0]["status"] == 400, (method, messages)

    assert len(client.get(_PAGES).json()) == 1
    assert client.get(f"{_PAGES}/{page_id}").json()["version"] == 1
    assert [e["id"] for e in feed(client)["events"]] == [1]


def test_older_schema_without_activity_events_opens_and_reopens_cleanly(env):
    # Create a populated DB, then drop activity_events to simulate a pre-NM-235 artifacts.db.
    with TestClient(artifacts_app.app) as c1:
        existing_page = c1.post(
            _PAGES, files={"file": ("legacy.html", b"legacy")}
        ).json()
        existing_note = c1.post(
            _NOTES, json={"page_id": existing_page["id"], "body": "pre-upgrade note"}
        ).json()
    db_path = env / "artifacts" / "artifacts.db"
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("DROP TABLE activity_events")
        db.execute("DELETE FROM sqlite_sequence WHERE name = 'activity_events'")
        db.commit()
        assert (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='activity_events'"
            ).fetchone()
            is None
        )

    # First open on older schema creates activity_events additively with no historical backfill.
    with TestClient(artifacts_app.app) as c2:
        assert c2.get(f"{_PAGES}/{existing_page['id']}").json()["title"] == "legacy"
        assert [n["id"] for n in c2.get(_NOTES).json()["notes"]] == [
            existing_note["id"]
        ]
        assert feed(c2) == {"events": [], "next_after": 0, "has_more": False}

        # First post-upgrade mutation starts at event id 1.
        updated = c2.put(
            f"{_PAGES}/{existing_page['id']}", files={"file": ("legacy.html", b"v2")}
        )
        assert updated.status_code == 200
        events = feed(c2)["events"]
        assert [(e["id"], e["kind"], e["object_id"]) for e in events] == [
            (1, "page_updated", existing_page["id"])
        ]

    # Reopen preserves existing data and outbox rows and continues monotonic ids.
    with TestClient(artifacts_app.app) as c3:
        assert [e["id"] for e in feed(c3)["events"]] == [1]
        note2 = c3.post(
            _NOTES, json={"page_id": existing_page["id"], "body": "post-reopen note"}
        )
        assert note2.status_code == 201
        events = feed(c3)["events"]
        assert [(e["id"], e["kind"]) for e in events] == [
            (1, "page_updated"),
            (2, "page_noted"),
        ]
        assert context(c3, 2).status_code == 200

    # Verify direct Storage reopen on the same DB is idempotent and passes integrity checks.
    with closing(sqlite3.connect(db_path)) as db:
        Storage(db, env / "artifacts" / "blobs")
        assert [row[0] for row in db.execute("PRAGMA integrity_check")] == ["ok"]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT count(*) FROM activity_events").fetchone()[0] == 2


def test_direct_storage_author_and_page_notes_atomicity(tmp_path):
    with closing(sqlite3.connect(tmp_path / "artifacts.db")) as db:
        store = Storage(db, tmp_path / "blobs")
        publisher = PagePublisher(store)
        with pytest.raises(InvalidActivityEvent):
            append_activity_event(
                db,
                kind="page_published",
                object_id="a" * 32,
                object_title="ok",
                author=ActivityAuthor(None, "alice"),  # type: ignore[arg-type]
                version=1,
            )
        assert db.execute("SELECT count(*) FROM activity_events").fetchone()[0] == 0
        # Direct page_notes.add with invalid author rejects before write.
        with pytest.raises(InvalidActivityEvent):
            page_notes.add(
                db,
                "a" * 32,
                None,
                None,
                None,
                None,
                "hello",
                ActivityAuthor("a" * 101, None),
            )
        assert db.execute("SELECT count(*) FROM page_notes").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM activity_events").fetchone()[0] == 0
        assert publisher.list() == []
