import json
import re
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from nm_svc_artifacts import app as artifacts_app
from nm_svc_artifacts import page_notes

_PAGES = "/artifacts/api/pages"
_NOTES = "/artifacts/api/page-notes"
_ORIGIN = "https://pages.test:10000"
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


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


def page(client, body=b"one"):
    response = client.post(_PAGES, files={"file": ("p.html", body)})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def replace(client, id, body):
    response = client.put(f"{_PAGES}/{id}", files={"file": ("p.html", body)})
    assert response.status_code == 200, response.text
    return response.json()


def add(client, page_id, body="note", **fields):
    response = client.post(_NOTES, json={"page_id": page_id, "body": body, **fields})
    assert response.status_code == 201, response.text
    return response.json()


def feed(client, **params):
    response = client.get(_NOTES, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def ids(client, **params):
    return [note["id"] for note in feed(client, **params)["notes"]]


def test_add_keeps_anchor_author_and_current_version(client):
    id = page(client)
    replace(client, id, b"two")
    note = client.post(
        _NOTES,
        json={
            "page_id": id,
            "body": "  the proof\r\nskips a step\u200b\tclip  ",
            "section": "shear-proof",
            "media": "clip_1",
            "at": 72.04,
        },
        headers={"X-Neenmachine-Author": "zeta/tutor"},
    )
    assert note.status_code == 201, note.text
    assert note.json() == {
        "id": note.json()["id"],
        "page_id": id,
        "version": 2,
        "section": "shear-proof",
        "media": "clip_1",
        "at": 72.0,
        "body": "the proof\nskips a step\tclip",
        "author": "zeta/tutor",
        "created_at": note.json()["created_at"],
        "resolved_at": None,
        "resolved_by": None,
        "resolved_version": None,
        "status": "open",
        "page_title": "p",
        "current_version": 2,
        "page_url": f"{_ORIGIN}/p/{id}/",
    }
    login = client.post(
        _NOTES,
        json={"page_id": id, "body": "older", "version": 1},
        headers={"Tailscale-User-Login": "henry@example.org"},
    ).json()
    assert (login["author"], login["version"], login["section"], login["at"]) == (
        "henry@example.org",
        1,
        None,
        None,
    )
    assert add(client, id)["author"] is None


@pytest.mark.parametrize(
    ("fields", "headers"),
    [
        ({"version": 0}, {}),
        ({"version": 3}, {}),
        ({"version": "1"}, {}),
        ({"media": "clip"}, {}),
        ({"at": 3.0}, {}),
        ({"media": "clip", "at": 86401}, {}),
        ({"media": "clip", "at": -1}, {}),
        ({"media": "c lip", "at": 1}, {}),
        ({"section": "x" * 65}, {}),
        ({"section": ""}, {}),
        ({"body": ""}, {}),
        ({"body": " \n\t\u200b "}, {}),
        ({"body": "x" * 4001}, {}),
        ({"body": "bad\x00byte"}, {}),
        ({"body": "esc\x1b[31m"}, {}),
        ({"body": "lone \ud800"}, {}),
        ({"body": 12}, {}),
        ({"kind": "feedback"}, {}),
        ({"page_id": 7}, {}),
        ({}, {"X-Neenmachine-Author": "a\tb"}),
    ],
)
def test_add_rejects_bad_input(client, fields, headers):
    id = page(client)
    replace(client, id, b"two")
    # Escaped JSON, so a lone surrogate reaches the server as \ud800 like from any client.
    payload = json.dumps({"page_id": id, "body": "ok"} | fields)
    response = client.post(
        _NOTES,
        content=payload,
        headers={"content-type": "application/json"} | headers,
    )
    assert response.status_code == 422, response.text
    assert feed(client)["notes"] == []
    assert [
        e["kind"] for e in client.get("/artifacts/api/events").json()["events"]
    ] == ["page_published", "page_updated"]


@pytest.mark.parametrize("fields", [{"media": "clip"}, {"at": 3.0}])
def test_media_without_at_names_those_fields(client, fields):
    id = page(client)
    response = client.post(_NOTES, json={"page_id": id, "body": "ok"} | fields)
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail.startswith("at: ") and "media and at" in detail, detail


def test_add_bounds(client, monkeypatch):
    id = page(client)
    assert client.post(_NOTES, json={"page_id": "nope", "body": "x"}).status_code == 404
    nan = client.post(
        _NOTES,
        content=f'{{"page_id": "{id}", "body": "x", "media": "c", "at": NaN}}',
        headers={"content-type": "application/json"},
    )
    assert nan.status_code == 422
    assert add(client, id, "x" * 4000)["body"] == "x" * 4000
    monkeypatch.setattr(page_notes, "MAX_NOTES_PER_PAGE", 3)
    add(client, id)
    add(client, id)
    full = client.post(_NOTES, json={"page_id": id, "body": "x"})
    assert full.status_code == 409
    assert full.json()["detail"].startswith("this page has 3 notes")
    assert add(client, page(client))["id"]  # The limit is per page.


def test_cursor_walks_every_note_once_and_ids_are_never_reused(client):
    a, b = page(client), page(client)
    made = [add(client, (a, b)[n % 2], f"n{n}")["id"] for n in range(7)]
    assert made == sorted(made)
    seen, after = [], 0
    while True:
        page_ = feed(client, after=after, limit=3)
        seen += [note["id"] for note in page_["notes"]]
        after = page_["next_after"]
        if not page_["has_more"]:
            break
    assert seen == made
    assert feed(client, after=after) == {
        "notes": [],
        "next_after": after,
        "has_more": False,
        "reset_required": False,
    }
    assert ids(client, after=made[2]) == made[3:]
    assert ids(client, page=b) == made[1::2]
    assert ids(client, page="nope") == []
    client.delete(f"{_NOTES}/{made[-1]}")
    assert add(client, a)["id"] == made[-1] + 1
    assert ids(client, after=made[-2]) == [made[-1] + 1]


def test_open_filter_and_reset_after_a_restore(client, env):
    id = page(client)
    first, second = add(client, id)["id"], add(client, id)["id"]
    client.patch(f"{_NOTES}/{first}", json={"resolved": True})
    assert ids(client, open="true") == [second]
    assert ids(client) == [first, second]
    # A cursor ahead of every id ever issued: the database went back to an older backup.
    reset = feed(client, after=second + 1)
    assert reset == {
        "notes": [],
        "next_after": 0,
        "has_more": False,
        "reset_required": True,
    }
    assert ids(client, after=reset["next_after"]) == [first, second]


@pytest.mark.parametrize(
    "params",
    [{"after": -1}, {"after": 2**63}, {"after": "x"}, {"limit": 0}, {"limit": 201}],
)
def test_list_rejects_bad_query(client, params):
    assert client.get(_NOTES, params=params).status_code == 422


def test_resolve_and_reopen(client):
    id = page(client)
    note = add(client, id)["id"]
    replace(client, id, b"two")
    replace(client, id, b"three")
    url = f"{_NOTES}/{note}"
    later = add(client, id, version=2)["id"]
    assert (
        client.patch(
            f"{_NOTES}/{later}", json={"resolved": True, "version": 1}
        ).status_code
        == 422
    )
    for bad in (
        {"resolved": True, "version": 4},
        {"resolved": True, "version": 0},
        {"resolved": False, "version": 2},
        {"resolved": "yes"},
        {},
        {"resolved": True, "extra": 1},
    ):
        assert client.patch(url, json=bad).status_code == 422, bad
    assert client.patch(f"{_NOTES}/999", json={"resolved": True}).status_code == 404
    assert client.patch(f"{_NOTES}/0", json={"resolved": True}).status_code == 422
    assert (
        client.patch(url, json={"resolved": True, "page": "other"}).status_code == 409
    )
    assert client.get(_NOTES).json()["notes"][0]["status"] == "open"

    done = client.patch(
        url,
        json={"resolved": True, "version": 3, "page": id},
        headers={"X-Neenmachine-Author": "zeta/tutor"},
    ).json()
    assert (done["status"], done["resolved_version"], done["resolved_by"]) == (
        "resolved",
        3,
        "zeta/tutor",
    )
    # Resolving again without a version keeps the recorded fix and the time.
    again = client.patch(
        url,
        json={"resolved": True},
        headers={"Tailscale-User-Login": "henry@example.org"},
    ).json()
    assert (again["resolved_version"], again["resolved_at"], again["resolved_by"]) == (
        3,
        done["resolved_at"],
        "henry@example.org",
    )
    reopened = client.patch(url, json={"resolved": False}).json()
    assert reopened["status"] == "open"
    assert (
        reopened["resolved_at"],
        reopened["resolved_by"],
        reopened["resolved_version"],
    ) == (None, None, None)
    plain = client.patch(url, json={"resolved": True}).json()
    assert (plain["status"], plain["resolved_version"]) == ("resolved", None)


def test_delete(client):
    note = add(client, page(client))["id"]
    assert client.delete(f"{_NOTES}/{note}").status_code == 204
    assert client.delete(f"{_NOTES}/{note}").status_code == 404
    assert client.delete(f"{_NOTES}/x").status_code == 422
    assert ids(client) == []


def test_revoke_deletes_only_that_pages_notes_and_versions_keep_them(client, env):
    kept, revoked = page(client), page(client)
    note = add(client, kept)["id"]
    gone = add(client, revoked)["id"]
    replace(client, kept, b"two")
    replace(client, kept, b"three")
    assert client.post(f"{_PAGES}/{kept}/versions/1/restore").status_code == 200
    assert client.delete(f"{_PAGES}/{kept}/versions/2").status_code == 204
    assert client.delete(f"{_PAGES}/{revoked}").status_code == 204
    notes = feed(client)["notes"]
    assert [(n["id"], n["version"], n["current_version"]) for n in notes] == [
        (note, 1, 4)
    ]
    assert client.patch(f"{_NOTES}/{gone}", json={"resolved": True}).status_code == 404
    # Every read joins pages, so only a raw count sees rows a revoke left behind.
    with closing(sqlite3.connect(env / "artifacts" / "artifacts.db")) as db:
        query = "SELECT count(*) FROM page_notes WHERE page_id = ?"
        assert db.execute(query, (revoked,)).fetchone() == (0,)


def test_list_shows_no_snapshot_token(client):
    id = page(client)
    add(client, id, section="s", media="m", at=1)
    text = client.get(_NOTES).text
    assert "/s/" not in text
    assert not _TOKEN.search(text)


def test_previous_release_revoke_cascades_on_new_schema(env):
    """The previous release never names page_notes; its revoke SQL must still remove them."""
    with TestClient(artifacts_app.app) as client:
        kept, revoked = page(client), page(client)
        kept_note = add(client, kept)["id"]
        add(client, revoked)
        add(client, revoked)
    with closing(sqlite3.connect(env / "artifacts" / "artifacts.db")) as db:
        db.execute(
            "PRAGMA foreign_keys=ON"
        )  # As nm_core.db.connect does for every release.
        # The previous release's revoke (pages.py at 01c476e): the page row, then its snapshots.
        db.execute("DELETE FROM pages WHERE id = ?", (revoked,))
        db.execute("DELETE FROM page_snapshots WHERE page_id = ?", (revoked,))
        db.commit()
        assert db.execute("SELECT page_id FROM page_notes").fetchall() == [(kept,)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    with TestClient(artifacts_app.app) as client:
        assert ids(client) == [kept_note]
        assert add(client, kept)["id"] == kept_note + 3
        # Revoking via previous-release SQL preserves immutable activity_events rows.
        events = client.get("/artifacts/api/events").json()["events"]
        assert [e["kind"] for e in events] == [
            "page_published",
            "page_published",
            "page_noted",
            "page_noted",
            "page_noted",
            "page_noted",
        ]
        revoked_note_event = next(
            e for e in events if e["kind"] == "page_noted" and e["object_id"] == revoked
        )
        ctx = client.get(
            f"/artifacts/api/events/{revoked_note_event['id']}/context"
        ).json()
        assert ctx["type"] == "page_revoked"
        assert ctx["page"] is None
        assert ctx["change"]["live"] is False
        assert ctx["change"]["resolved"] is None
