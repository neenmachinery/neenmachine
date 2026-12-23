import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from threading import Barrier
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from nm_core.db import connect
from nm_core.pages import PAGES_DISPATCH
from nm_svc_artifacts import app as artifacts_app
from nm_svc_artifacts import storage as artifacts_storage

_PAGES = "/artifacts/api/pages"
_ORIGIN = "https://pages.test:10000"
_DISPATCH = {PAGES_DISPATCH: "1"}
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_PAGES_ORIGIN", _ORIGIN)
    monkeypatch.delenv("NM_ARTIFACTS_DIR", raising=False)
    with TestClient(artifacts_app.app) as client:
        yield client


def zipped(*entries):
    file = BytesIO()
    with ZipFile(file, "w") as archive:
        for path, body in entries:
            archive.writestr(path, body)
    return {"file": ("bundle.zip", file.getvalue())}


def page_json(title, series=None):
    manifest = {"schema": 1, "title": title}
    if series:
        manifest["series"] = {"slug": series, "title": series, "position": 1}
    return ("page.json", json.dumps(manifest).encode())


def blob(sha):
    return artifacts_app.api.state.storage.blob_path(sha)


def referenced(sha):
    with closing(connect("artifacts")) as db:
        return bool(
            db.execute(
                "SELECT 1 FROM blob_references WHERE sha256 = ?", (sha,)
            ).fetchone()
        )


def current_token(page_id):
    with closing(connect("artifacts")) as db:
        return db.execute(
            """SELECT s.token FROM pages p JOIN page_snapshots s ON s.id = p.current_snapshot_id
               WHERE p.id = ?""",
            (page_id,),
        ).fetchone()[0]


def served(client, token, path=""):
    response = client.get(f"/s/{token}/{path}", headers=_DISPATCH)
    return response.content if response.status_code == 200 else None


def view(client, id, version):
    """The view redirect's token, after checking the redirect's shape."""
    response = client.get(
        f"{_PAGES}/{id}/versions/{version}/view", follow_redirects=False
    )
    assert response.status_code == 302, response.text
    assert response.headers["cache-control"] == "no-store"
    match = re.fullmatch(
        rf"{re.escape(_ORIGIN)}/s/({_TOKEN.pattern})/", response.headers["location"]
    )
    assert match, response.headers["location"]
    return match[1]


def publish_three_versions(client):
    first = client.post(
        _PAGES,
        files=zipped(
            ("index.html", b"one"), ("only-v1.txt", b"unique"), page_json("One", "la")
        ),
        headers={"X-Neenmachine-Author": "zeta/tutor"},
    ).json()
    id = first["id"]
    for body, note in ((b"two", "second"), (b"three", None)):
        data = {"note": note} if note else None
        response = client.put(
            f"{_PAGES}/{id}",
            files={"file": ("x.html", body)},
            data=data,
            headers={"Tailscale-User-Login": "henry@example.org"},
        )
        assert response.status_code == 200, response.text
    return first


def test_replace_keeps_versions_and_retires_reader_tokens(client):
    first = publish_three_versions(client)
    id = first["id"]
    assert first["version"] == 1
    reader_token = current_token(id)
    response = client.put(
        f"{_PAGES}/{id}",
        files={"file": ("x.html", b"four")},
        data={"note": "  slowed the clip  "},
        headers={"X-Neenmachine-Author": "agent", "Tailscale-User-Login": "henry"},
    )
    assert response.json()["version"] == 4 and response.json()["title"] == "One"
    assert served(client, reader_token) is None

    listed = client.get(f"{_PAGES}/{id}/versions")
    assert listed.status_code == 200
    rows = listed.json()
    assert [
        (row["version"], row["current"], row["note"], row["published_by"])
        for row in rows
    ] == [
        (4, True, "slowed the clip", "agent"),
        (3, False, None, "henry@example.org"),
        (2, False, "second", "henry@example.org"),
        (1, False, None, "zeta/tutor"),
    ]
    assert rows[-1] | {"created_at": None} == {
        "version": 1,
        "current": False,
        "note": None,
        "published_by": "zeta/tutor",
        "created_at": None,
        "size": 3 + 6 + len(page_json("One", "la")[1]),
        "file_count": 3,
        "title": "One",
        "restored_from": None,
    }
    with closing(connect("artifacts")) as db:
        tokens = [row[0] for row in db.execute("SELECT token FROM page_snapshots")]
    assert tokens and not any(token in listed.text for token in tokens)

    old = view(client, id, 1)
    assert old != current_token(id)
    assert served(client, old) == b"one"
    assert served(client, old, "only-v1.txt") == b"unique"
    delivered = client.get(f"/s/{old}/", headers=_DISPATCH)
    assert "sandbox allow-scripts" in delivered.headers["content-security-policy"]
    assert (
        view(client, id, 1) == old
    )  # A version keeps its token until it is current again.
    assert client.get(f"{_PAGES}/{id}/versions/9/view").status_code == 404
    assert client.get(f"{_PAGES}/missing/versions/1/view").status_code == 404
    assert client.get(f"{_PAGES}/missing/versions").status_code == 404


def test_restore_appends_and_refuses_stale_or_missing(client):
    first = publish_three_versions(client)
    id = first["id"]
    url = f"{_PAGES}/{id}"
    assert client.patch(url, json={"done": True}).status_code == 200
    done = client.get(url).json()
    assert done["title"] == "One" and done["series"] is None and done["version"] == 3

    restore = f"{url}/versions/1/restore"
    assert client.post(f"{url}/versions/3/restore").status_code == 409
    assert client.post(f"{url}/versions/7/restore").status_code == 404
    assert client.post(f"{_PAGES}/nope/versions/1/restore").status_code == 404
    stale = client.post(restore, json={"if_current": 2})
    assert stale.status_code == 409 and stale.json() == {"detail": "the page changed"}

    response = client.post(
        restore,
        json={"note": "undo the rewrite", "if_current": 3},
        headers={"X-Neenmachine-Author": "henry"},
    )
    assert response.status_code == 200, response.text
    page = response.json()
    assert page["version"] == 4 and page["title"] == "One"
    assert page["series"] == {"slug": "la", "title": "la", "position": 1}
    assert (
        page["done_at"] == done["done_at"] and page["updated_at"] > done["updated_at"]
    )
    assert served(client, current_token(id)) == b"one"
    assert served(client, current_token(id), "only-v1.txt") == b"unique"
    assert client.get(f"{url}/versions").json()[0] | {"created_at": None} == {
        "version": 4,
        "current": True,
        "note": "undo the rewrite",
        "published_by": "henry",
        "created_at": None,
        "size": page["size"],
        "file_count": 3,
        "title": "One",
        "restored_from": 1,
    }

    # Undo with the number it saw as current: restore version 3 as version 5.
    undo = client.post(f"{url}/versions/3/restore", json={"if_current": 4})
    assert undo.json()["version"] == 5 and undo.json()["series"] is None
    assert client.post(restore, json={"if_current": 4}).status_code == 409

    # A version whose files are gone is refused, and nothing changes.
    unique = sha256(b"unique").hexdigest()
    before = client.get(f"{url}/versions").json()
    blob(unique).unlink()
    missing = client.post(f"{url}/versions/1/restore")
    assert missing.status_code == 409
    assert missing.json() == {"detail": "this version's files are missing"}
    assert client.get(f"{url}/versions").json() == before


def test_restore_moves_the_page_title(client):
    page = client.post(
        _PAGES, files=zipped(("index.html", b"one"), page_json("First"))
    ).json()
    url = f"{_PAGES}/{page['id']}"
    renamed = client.put(url, files=zipped(("index.html", b"two"), page_json("Second")))
    assert renamed.json()["title"] == "Second"
    restored = client.post(f"{url}/versions/1/restore").json()
    assert restored["title"] == "First"
    assert client.get(f"{url}/versions").json()[0]["title"] == "First"


def test_delete_version_frees_only_unshared_blobs(client):
    shared = sha256(b"shared").hexdigest()
    unique = sha256(b"v1 only").hexdigest()
    artifact_bytes = sha256(b"artifact too").hexdigest()
    assert client.post(
        "/artifacts/api/files", files={"file": ("a.txt", b"artifact too")}
    ).is_success
    page = client.post(
        _PAGES,
        files=zipped(
            ("index.html", b"v1"),
            ("unique.txt", b"v1 only"),
            ("shared.txt", b"shared"),
            ("artifact.txt", b"artifact too"),
        ),
    ).json()
    url = f"{_PAGES}/{page['id']}"
    v2 = zipped(("index.html", b"v2"), ("shared.txt", b"shared"))
    assert client.put(url, files=v2).json()["version"] == 2

    assert client.delete(f"{url}/versions/2").status_code == 409
    assert client.delete(f"{url}/versions/3").status_code == 404
    assert client.delete(f"{_PAGES}/nope/versions/1").status_code == 404
    assert blob(unique).is_file() and referenced(unique)
    assert client.delete(f"{url}/versions/1").status_code == 204
    assert not blob(unique).exists() and not referenced(unique)
    assert blob(shared).is_file() and referenced(shared)
    assert blob(artifact_bytes).is_file() and referenced(artifact_bytes)
    assert [v["version"] for v in client.get(f"{url}/versions").json()] == [2]
    assert client.delete(f"{url}/versions/1").status_code == 404

    # Revoke removes every version; the artifact keeps its own blob.
    assert client.put(url, files={"file": ("x.html", b"v3")}).status_code == 200
    assert client.delete(url).status_code == 204
    assert not blob(shared).exists()
    assert blob(artifact_bytes).is_file()
    with closing(connect("artifacts")) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM page_snapshots WHERE page_id IS NOT NULL"
            ).fetchone()[0]
            == 0
        )


def test_retention_prunes_oldest_versions(client, monkeypatch):
    monkeypatch.setattr(artifacts_storage, "KEEP_VERSIONS", 3)
    page = client.post(_PAGES, files={"file": ("p.html", b"body 1")}).json()
    url = f"{_PAGES}/{page['id']}"
    for n in range(2, 6):
        assert client.put(
            url, files={"file": ("p.html", f"body {n}".encode())}
        ).is_success
    # Restoring the oldest kept version must not prune its own copy away.
    oldest_kept = 3
    restored = client.post(f"{url}/versions/{oldest_kept}/restore").json()
    assert restored["version"] == 6
    assert served(client, current_token(page["id"])) == f"body {oldest_kept}".encode()
    versions = [v["version"] for v in client.get(f"{url}/versions").json()]
    assert versions == [6, 5, 4]
    for n in range(1, 6):
        alive = n >= 4 or n == oldest_kept
        assert blob(sha256(f"body {n}".encode()).hexdigest()).exists() == alive


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("put", "", {"files": {"file": ("x.html", b"x")}, "data": {"note": "a" * 501}}),
        ("put", "", {"files": {"file": ("x.html", b"x")}, "data": {"note": "   "}}),
        ("put", "", {"files": {"file": ("x.html", b"x")}, "data": {"note": "a\x07b"}}),
        ("put", "", {"files": {"file": ("x.html", b"x")}, "data": {"title": "t"}}),
        (
            "put",
            "",
            {
                "files": {"file": ("x.html", b"x")},
                "headers": [
                    ("X-Neenmachine-Author", "a"),
                    ("X-Neenmachine-Author", "b"),
                ],
            },
        ),
        ("put", "/from-artifact", {"json": {"artifact_id": "a", "note": "x" * 501}}),
        ("put", "/from-folder", {"json": {"folder_id": "f", "note": "\u202e"}}),
        ("put", "/from-folder", {"json": {"folder_id": "f", "title": "t"}}),
        (
            "put",
            "",
            {"params": {"if_current": "0"}, "files": {"file": ("x.html", b"x")}},
        ),
        (
            "put",
            "",
            {"params": {"if_current": "-1"}, "files": {"file": ("x.html", b"x")}},
        ),
        (
            "put",
            "",
            {
                "params": {"if_current": str(2**31)},
                "files": {"file": ("x.html", b"x")},
            },
        ),
        (
            "put",
            "",
            {"params": {"if_current": "abc"}, "files": {"file": ("x.html", b"x")}},
        ),
        (
            "put",
            "",
            {"params": {"if_current": ""}, "files": {"file": ("x.html", b"x")}},
        ),
        (
            "put",
            "/from-artifact",
            {"params": {"if_current": "0"}, "json": {"artifact_id": "a"}},
        ),
        (
            "put",
            "/from-artifact",
            {"params": {"if_current": str(2**31)}, "json": {"artifact_id": "a"}},
        ),
        (
            "put",
            "/from-folder",
            {"params": {"if_current": "0"}, "json": {"folder_id": "f"}},
        ),
        (
            "put",
            "/from-folder",
            {"params": {"if_current": str(2**31)}, "json": {"folder_id": "f"}},
        ),
        ("post", "/versions/1/restore", {"json": {"note": "ok", "extra": 1}}),
        ("post", "/versions/1/restore", {"json": {"if_current": "1"}}),
        ("post", "/versions/1/restore", {"json": {"if_current": 0}}),
        ("post", "/versions/1/restore", {"json": {"note": "\n"}}),
        ("post", "/versions/1/restore", {"headers": {"X-Neenmachine-Author": "a\tb"}}),
        ("post", "/versions/0/restore", {}),
        ("post", "/versions/2147483648/restore", {}),
        ("get", "/versions/x/view", {}),
        ("delete", "/versions/0", {}),
    ],
)
def test_version_input_is_validated(client, method, path, kwargs):
    page = client.post(_PAGES, files={"file": ("p.html", b"one")}).json()
    client.put(f"{_PAGES}/{page['id']}", files={"file": ("p.html", b"two")})
    url = f"{_PAGES}/{page['id']}"
    before = client.get(f"{url}/versions").json()
    response = getattr(client, method)(url + path, **kwargs)
    assert response.status_code == 422, response.text
    assert client.get(f"{url}/versions").json() == before


def test_previous_release_on_new_schema_then_startup_reconcile(monkeypatch, tmp_path):
    """Run the previous release's writes (dbeec82, pages.py) on the new schema, then restart."""
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_PAGES_ORIGIN", _ORIGIN)
    monkeypatch.delenv("NM_ARTIFACTS_DIR", raising=False)
    with TestClient(artifacts_app.app) as client:
        kept = client.post(_PAGES, files={"file": ("k.html", b"kept 1")}).json()["id"]
        for n in (2, 3):
            client.put(
                f"{_PAGES}/{kept}", files={"file": ("k.html", f"kept {n}".encode())}
            )
        revoked = client.post(_PAGES, files={"file": ("r.html", b"orphan")}).json()[
            "id"
        ]
        client.put(f"{_PAGES}/{revoked}", files={"file": ("r.html", b"revoked now")})
        preview = client.post(
            "/artifacts/api/files", files={"file": ("a.html", b"preview")}
        ).json()["id"]
    with closing(sqlite3.connect(tmp_path / "artifacts" / "artifacts.db")) as db:
        db.execute("PRAGMA foreign_keys=ON")
        # A snapshot that is no page's version: the sweep must not treat it as an orphan.
        (bare_sha,) = db.execute("SELECT sha256 FROM page_assets LIMIT 1").fetchone()
        db.execute(
            "INSERT INTO page_snapshots (id, token, created_at) VALUES ('bare', ?, 'now')",
            ("b" * 43,),
        )
        db.execute(
            """INSERT INTO page_assets (snapshot_id, path, mime, size, sha256)
               VALUES ('bare', 'index.html', 'text/html', 1, ?)""",
            (bare_sha,),
        )
        # The previous release's replace: a new unnumbered snapshot, then delete the old one.
        (old,) = db.execute(
            "SELECT current_snapshot_id FROM pages WHERE id = ?", (kept,)
        ).fetchone()
        db.execute(
            """INSERT INTO page_snapshots (id, token, created_at, kind)
               VALUES ('prev', ?, 'now', NULL)""",
            ("p" * 43,),
        )
        db.execute(
            """INSERT INTO page_assets (snapshot_id, path, mime, size, sha256)
               VALUES ('prev', 'index.html', 'text/html', 6, ?)""",
            (sha256(b"kept 1").hexdigest(),),
        )
        db.execute(
            """UPDATE pages SET current_snapshot_id = ?, updated_at = ?,
               title = coalesce(?, title) WHERE id = ?""",
            ("prev", "now", None, kept),
        )
        db.execute("DELETE FROM page_snapshots WHERE id = ?", (old,))
        # The previous release's revoke: the page row, then its current snapshot.
        (current,) = db.execute(
            "SELECT current_snapshot_id FROM pages WHERE id = ?", (revoked,)
        ).fetchone()
        db.execute("DELETE FROM pages WHERE id = ?", (revoked,))
        db.execute("DELETE FROM page_snapshots WHERE id = ?", (current,))
        # The previous release's create.
        db.execute(
            "INSERT INTO page_snapshots (id, token, created_at) VALUES ('new', ?, 'now')",
            ("n" * 43,),
        )
        db.execute(
            """INSERT INTO page_assets (snapshot_id, path, mime, size, sha256)
               VALUES ('new', 'index.html', 'text/html', 6, ?)""",
            (sha256(b"kept 1").hexdigest(),),
        )
        db.execute(
            """INSERT INTO pages (id, title, current_snapshot_id, created_at, updated_at)
               VALUES ('made', 'made before', 'new', 'now', 'now')"""
        )
        db.commit()
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []

    with TestClient(artifacts_app.app) as client:
        kept_versions = client.get(f"{_PAGES}/{kept}/versions").json()
        # The version the previous release deleted stays gone, and 3 is never reused.
        assert [(v["version"], v["current"]) for v in kept_versions] == [
            (4, True),
            (2, False),
            (1, False),
        ]
        assert kept_versions[0]["title"] == "k"
        stale = client.post(
            f"{_PAGES}/{kept}/versions/1/restore", json={"if_current": 3}
        )
        assert stale.status_code == 409
        made = client.get(f"{_PAGES}/made/versions").json()
        assert [(v["version"], v["title"]) for v in made] == [(1, "made before")]
        assert client.get(f"{_PAGES}/{revoked}/versions").status_code == 404
        assert not blob(sha256(b"orphan").hexdigest()).exists()
        preview_url = client.get(f"/artifacts/api/files/{preview}").json()[
            "preview_url"
        ]
        assert (
            client.get(
                preview_url.removeprefix(_ORIGIN),
                headers=_DISPATCH,
                follow_redirects=True,
            ).content
            == b"preview"
        )
        assert served(client, "b" * 43) is not None
    with closing(sqlite3.connect(tmp_path / "artifacts" / "artifacts.db")) as db:
        assert db.execute(
            "SELECT count(*) FROM page_snapshots WHERE page_id = ?", (revoked,)
        ).fetchone() == (0,)
        assert db.execute(
            "SELECT last_version FROM pages WHERE id = ?", (kept,)
        ).fetchone() == (4,)


def test_replace_if_current_matches_once_and_rejects_stale(client):
    first = client.post(_PAGES, files={"file": ("p.html", b"v1")}).json()
    id = first["id"]
    url = f"{_PAGES}/{id}"

    matched = client.put(
        url, params={"if_current": 1}, files={"file": ("p.html", b"v2")}
    )
    assert matched.status_code == 200, matched.text
    assert matched.json()["version"] == 2
    assert served(client, current_token(id)) == b"v2"

    facts_before = client.get(url).json()
    versions_before = client.get(f"{url}/versions").json()
    token_before = current_token(id)
    events_before = client.get("/artifacts/api/events").json()["events"]

    stale_body = b"stale-replacement-body"
    stale = client.put(
        url, params={"if_current": 1}, files={"file": ("p.html", stale_body)}
    )
    assert stale.status_code == 409, stale.text
    assert stale.json() == {"detail": "the page changed"}
    assert client.get(url).json() == facts_before
    assert client.get(f"{url}/versions").json() == versions_before
    assert current_token(id) == token_before
    assert served(client, token_before) == b"v2"
    assert client.get("/artifacts/api/events").json()["events"] == events_before
    stale_sha = sha256(stale_body).hexdigest()
    assert not blob(stale_sha).exists() and not referenced(stale_sha)

    # Upper valid bound is accepted as an integer and conflicts when higher than current.
    max_bound = client.put(
        url, params={"if_current": 2**31 - 1}, files={"file": ("p.html", b"v-max")}
    )
    assert max_bound.status_code == 409 and max_bound.json() == {
        "detail": "the page changed"
    }

    # Missing page still returns 404 when if_current is supplied.
    missing = client.put(
        f"{_PAGES}/missing",
        params={"if_current": 1},
        files={"file": ("p.html", b"missing")},
    )
    assert missing.status_code == 404

    # Omitted if_current remains unconditional.
    unconditional = client.put(url, files={"file": ("p.html", b"v3")})
    assert unconditional.status_code == 200, unconditional.text
    assert unconditional.json()["version"] == 3


def test_replace_if_current_all_three_sources(client):
    page = client.post(_PAGES, files={"file": ("p.html", b"v1")}).json()
    id = page["id"]
    url = f"{_PAGES}/{id}"

    art = client.post(
        "/artifacts/api/files", files={"file": ("art.html", b"from-artifact")}
    )
    assert art.status_code == 201, art.text
    artifact_id = art.json()["id"]

    folder = client.post("/artifacts/api/folders", json={"name": "bundle"})
    assert folder.status_code == 201, folder.text
    folder_id = folder.json()["id"]
    folder_file = client.post(
        "/artifacts/api/files",
        params={"folder": folder_id},
        files={"file": ("index.html", b"from-folder")},
    )
    assert folder_file.status_code == 201, folder_file.text

    sources = [
        ("", {"files": {"file": ("up.html", b"from-upload")}}, b"from-upload"),
        ("/from-artifact", {"json": {"artifact_id": artifact_id}}, b"from-artifact"),
        ("/from-folder", {"json": {"folder_id": folder_id}}, b"from-folder"),
    ]
    for expected_version, (suffix, kwargs, expected_body) in enumerate(
        sources, start=1
    ):
        facts_before = client.get(url).json()
        versions_before = client.get(f"{url}/versions").json()
        token_before = current_token(id)
        events_before = client.get("/artifacts/api/events").json()["events"]

        stale = client.put(
            url + suffix, params={"if_current": expected_version + 1}, **kwargs
        )
        assert stale.status_code == 409, stale.text
        assert stale.json() == {"detail": "the page changed"}
        assert client.get(url).json() == facts_before
        assert client.get(f"{url}/versions").json() == versions_before
        assert current_token(id) == token_before
        assert client.get("/artifacts/api/events").json()["events"] == events_before

        ok = client.put(url + suffix, params={"if_current": expected_version}, **kwargs)
        assert ok.status_code == 200, ok.text
        assert ok.json()["version"] == expected_version + 1
        assert served(client, current_token(id)) == expected_body


def test_replace_if_current_concurrent_race(client):
    page = client.post(_PAGES, files={"file": ("p.html", b"v1")}).json()
    id = page["id"]
    url = f"{_PAGES}/{id}"
    barrier = Barrier(2, timeout=5)

    def send(body: bytes):
        barrier.wait()
        return client.put(
            url, params={"if_current": 1}, files={"file": ("p.html", body)}
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(send, [b"winner-a", b"winner-b"], timeout=10))

    statuses = sorted(response.status_code for response in responses)
    assert statuses == [200, 409]
    ok = next(r for r in responses if r.status_code == 200)
    conflict = next(r for r in responses if r.status_code == 409)
    assert ok.json()["version"] == 2
    assert conflict.json() == {"detail": "the page changed"}
    assert [v["version"] for v in client.get(f"{url}/versions").json()] == [2, 1]
    events = client.get("/artifacts/api/events").json()["events"]
    assert [e["kind"] for e in events] == ["page_published", "page_updated"]
    assert served(client, current_token(id)) in (b"winner-a", b"winner-b")
