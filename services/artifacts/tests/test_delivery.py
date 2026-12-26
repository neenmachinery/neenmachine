import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from threading import Event
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from nm_svc_artifacts.app import app
from nm_svc_artifacts.file_response import SingleRangeFileResponse

_API = "/artifacts/api"
_LEGACY_FILE_COLUMNS = "id, name, mime, size, sha256, created_at, folder_id"
_DISPATCH = {"X-NM-Pages": "1"}
_CDN = "https://cdn.jsdelivr.net https://unpkg.com https://cdnjs.cloudflare.com https://esm.sh"
_P = "https://pages.test:10000"
_POLICY = (
    f"sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' 'wasm-unsafe-eval' {_P} {_CDN}; "
    f"style-src 'unsafe-inline' {_P} {_CDN}; img-src {_P} data: blob:; font-src {_P} data:; "
    f"media-src {_P} blob:; connect-src {_P}; worker-src {_P} blob:; object-src 'none'; "
    "base-uri 'none'; form-action 'none'; frame-src 'none'; frame-ancestors https://pages.test"
)


@pytest.fixture
def data_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_PAGES_ORIGIN", _P)
    monkeypatch.delenv("NM_ARTIFACTS_DIR", raising=False)
    return tmp_path / "artifacts"


@pytest.fixture
def client(data_dir):
    with TestClient(app, follow_redirects=False) as client:
        yield client


@pytest.fixture
def legacy_db(data_dir):
    data_dir.mkdir()
    with closing(sqlite3.connect(data_dir / "artifacts.db")) as db:
        db.executescript("""
            CREATE TABLE folders (id TEXT PRIMARY KEY, parent_id TEXT REFERENCES folders(id),
                name TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE (parent_id, name));
            CREATE TABLE files (id TEXT PRIMARY KEY, name TEXT NOT NULL, mime TEXT NOT NULL,
                size INTEGER NOT NULL, sha256 TEXT NOT NULL, created_at TEXT NOT NULL,
                folder_id TEXT REFERENCES folders(id));
            INSERT INTO folders (id, parent_id, name, created_at)
            VALUES ('legacy', NULL, 'Reports', '2026-01-01T00:00:00Z');
        """)
        db.row_factory = sqlite3.Row
        yield db


def legacy_artifact(db, data_dir, id, name, body, mime="text/html"):
    digest = sha256(body).hexdigest()
    blob = data_dir / "blobs" / digest[:2] / digest
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(body)
    with db:
        db.execute(
            """INSERT INTO files (id, name, mime, size, sha256, created_at, folder_id)
               VALUES (?, ?, ?, ?, ?, '2026-01-01T00:00:00Z', 'legacy')""",
            (id, name, mime, len(body), digest),
        )
    return blob


def publish(client):
    bundle = BytesIO()
    with ZipFile(bundle, "w") as archive:
        for path, body in {
            "index.html": "<script>document.title='ran'</script>",
            "dir/index.html": "subdirectory",
            "doc.htm": "<p>alternate html</p>",
            "dir/café.js": "abcdef",
            "data.map": "{}",
            "asset.unknown": "???",
        }.items():
            archive.writestr(path, body)
    result = client.post(
        f"{_API}/pages", files={"file": ("bundle.zip", bundle.getvalue())}
    )
    assert result.status_code == 201, result.text
    return f"/p/{result.json()['id']}/"


def read(client, path, method="GET", **headers):
    response = client.request(method, path, headers={**_DISPATCH, **headers})
    assert response.headers.get_list("content-security-policy") == [_POLICY]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cross-origin-opener-policy"] == "same-origin"
    assert response.headers["permissions-policy"] == (
        "camera=(), microphone=(), geolocation=(), display-capture=(), usb=(), serial=(), "
        "bluetooth=(), payment=(), accelerometer=(), gyroscope=(), magnetometer=()"
    )
    assert "access-control-allow-credentials" not in response.headers
    assert "set-cookie" not in response.headers
    return response


def test_legacy_html_preview_delivers_and_survives_restart(legacy_db, data_dir):
    id = "a" * 32
    text_id = "b" * 32
    body = b"<h1>Legacy report</h1>"
    blob = legacy_artifact(legacy_db, data_dir, id, "report.HTM", body)
    legacy_artifact(legacy_db, data_dir, text_id, "notes.txt", body, "text/plain")
    expected = dict(
        legacy_db.execute(
            f"SELECT {_LEGACY_FILE_COLUMNS} FROM files WHERE id = ?", (id,)
        ).fetchone()
    )
    cap = None
    for _ in range(2):
        with TestClient(app, follow_redirects=False) as client:
            artifact = client.get(f"{_API}/files/{id}").json()
            assert {key: artifact[key] for key in expected} == expected
            assert artifact["kind"] == "html"
            assert artifact["preview_url"] == f"{_P}/a/{id}/"
            stable = read(client, artifact["preview_url"])
            assert stable.status_code == 302
            if cap is None:
                cap = stable.headers["location"]
            assert stable.headers["location"] == cap
            document = read(client, cap)
            assert document.status_code == 200
            assert document.headers["content-type"] == "text/html"
            assert document.content == body
            for key in ("raw_url", "download_url"):
                raw = client.get(artifact[key])
                assert raw.status_code == 200 and raw.content == body
                assert raw.headers["content-type"].startswith("text/plain")
                assert raw.headers["content-disposition"].startswith("attachment")
                assert raw.headers["content-security-policy"] == "sandbox"
            text = client.get(f"{_API}/files/{text_id}").json()
            assert text["kind"] == "text" and "preview_url" not in text
        assert [
            row[0]
            for row in legacy_db.execute("SELECT artifact_id FROM artifact_previews")
        ] == [id]
        assert (
            legacy_db.execute("SELECT COUNT(*) FROM page_snapshots").fetchone()[0] == 1
        )
        assert [
            row[0] for row in legacy_db.execute("SELECT sha256 FROM page_assets")
        ] == [blob.name]
        assert set((data_dir / "blobs").rglob("*")) == {blob.parent, blob}


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("missing", "No such file"),
        ("corrupt", "Asset digest does not match"),
        ("invalid", "HTML must not contain <base>"),
    ],
)
def test_invalid_legacy_html_aborts_startup_and_rolls_back(
    legacy_db, data_dir, failure, reason
):
    good_id, bad_id = "a" * 32, "b" * 32
    good_blob = legacy_artifact(
        legacy_db, data_dir, good_id, "good.html", b"<p>good</p>"
    )
    body = b"<base href='/'>" if failure == "invalid" else b"<p>bad</p>"
    bad_blob = legacy_artifact(legacy_db, data_dir, bad_id, "bad.html", body)
    if failure == "missing":
        bad_blob.unlink()
    elif failure == "corrupt":
        bad_blob.write_bytes(b"x" * len(body))
    blobs = {path: path.read_bytes() for path in (data_dir / "blobs").glob("*/*")}
    files = legacy_db.execute(
        f"SELECT {_LEGACY_FILE_COLUMNS} FROM files ORDER BY id"
    ).fetchall()

    # The healthy row sorts first, so its new snapshot is part of the rollback.
    with (
        pytest.raises(
            RuntimeError, match=f"Cannot backfill HTML preview for artifact {bad_id}"
        ) as error,
        TestClient(app),
    ):
        pytest.fail("startup must not serve requests with a missing preview")
    assert reason in str(error.value.__cause__)
    for table in ("artifact_previews", "page_snapshots", "page_assets"):
        assert legacy_db.execute(f"SELECT 1 FROM {table}").fetchall() == []
    assert (
        legacy_db.execute(
            f"SELECT {_LEGACY_FILE_COLUMNS} FROM files ORDER BY id"
        ).fetchall()
        == files
    )
    assert {
        path: path.read_bytes() for path in (data_dir / "blobs").glob("*/*")
    } == blobs
    assert good_blob.read_bytes() == b"<p>good</p>"
    if failure != "invalid":
        bad_blob.write_bytes(body)
        with TestClient(app) as client:
            assert client.get(f"/a/{bad_id}/", headers=_DISPATCH).content == body
        assert (
            legacy_db.execute("SELECT COUNT(*) FROM artifact_previews").fetchone()[0]
            == 2
        )


def test_stable_and_preview_redirect_then_revocation(client):
    stable = publish(client)
    preview = client.post(
        f"{_API}/files", files={"file": ("preview.htm", b"<p>preview</p>")}
    )
    assert preview.status_code == 201
    artifact = preview.json()
    raw = client.get(artifact["raw_url"])
    assert raw.headers["content-type"].startswith("text/plain")
    assert raw.headers["content-security-policy"] == "sandbox"

    for url, delete_url in [
        (stable, f"{_API}/pages/{stable.split('/')[2]}"),
        (f"/a/{artifact['id']}/", f"{_API}/files/{artifact['id']}"),
    ]:
        slash = read(client, url[:-1] + "?secret=discard")
        assert slash.status_code == 302 and slash.headers["location"] == url
        redirect = read(
            client, url, "HEAD", Origin="null", Referer="https://other.test/"
        )
        assert redirect.status_code == 302 and redirect.content == b""
        assert redirect.headers["cache-control"] == "no-store"
        assert "access-control-allow-origin" not in redirect.headers
        cap = redirect.headers["location"]
        assert len(cap) == 47 and cap.startswith("/s/") and cap.endswith("/")
        assert read(client, cap, Origin="https://other.test").status_code == 200
        assert client.get(cap).status_code == 404
        assert client.delete(delete_url).is_success
        revoked = read(client, cap)
        absent = read(client, f"/s/{'C' * 43}/")
        assert (
            revoked.status_code
            == absent.status_code
            == read(client, url).status_code
            == 404
        )
        assert (
            revoked.headers == absent.headers
            and revoked.content == absent.content == b"Not found"
        )
        assert "access-control-allow-origin" not in revoked.headers
        assert cap not in revoked.text and "location" not in revoked.headers
    assert client.get(artifact["raw_url"]).status_code == 404


def test_exact_assets_path_and_http_semantics(client, caplog, monkeypatch):
    cap = read(client, publish(client)).headers["location"]
    for path in ("", "doc.htm", "dir/index.html"):
        doc = read(client, cap + path)
        assert doc.status_code == 200
        assert doc.headers["content-type"] == "text/html"
        assert doc.headers["content-disposition"] == "inline"
        assert doc.headers["cross-origin-resource-policy"] == "cross-origin"
        assert doc.headers["cache-control"] == "no-cache"
        assert "access-control-allow-origin" not in doc.headers
    for invalid in (
        "dir/",
        "/index.html",
        "dir//index.html",
        "dir%2Findex.html",
        "dir%5cindex.html",
        "%2e/index.html",
        "dir/%2e%2e/index.html",
        "%2569ndex.html",
        "dir/cafe%CC%81.js",
        "%FF",
        "%00",
        "%",
        "%GG",
    ):
        assert read(client, cap + invalid).status_code == 404, invalid
    for path in (cap[:-1], "/s/", "/artifacts/api/pages", "/api/services", "/"):
        assert read(client, path).status_code == 404
    for method in ("POST", "PATCH", "DELETE", "OPTIONS"):
        rejected = read(client, cap, method, Origin="null")
        assert rejected.status_code == 405 and rejected.headers["allow"] == "GET, HEAD"
        assert "access-control-allow-origin" not in rejected.headers

    asset = cap + "dir/caf%C3%A9.js"
    full = read(client, asset)
    assert full.content == b"abcdef"
    assert full.headers["content-type"] == "text/javascript"
    assert full.headers["etag"] == f'"{sha256(full.content).hexdigest()}"'
    assert full.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert full.headers["access-control-allow-origin"] == "null"
    assert full.headers["vary"] == "Origin"
    assert read(client, cap + "data.map").headers["content-type"] == "application/json"
    assert (
        read(client, cap + "asset.unknown").headers["content-type"]
        == "application/octet-stream"
    )
    head = read(client, asset, "HEAD")
    assert head.headers == full.headers and not head.content
    partial = read(client, asset, Range="bytes=1-2")
    assert partial.status_code == 206 and partial.content == b"bc"
    assert partial.headers["content-range"] == "bytes 1-2/6"
    assert read(client, asset, Range="bytes=1-2,4-5").content == full.content
    not_modified = read(client, asset, **{"If-None-Match": f"W/{full.headers['etag']}"})
    assert not_modified.status_code == 304 and not not_modified.content
    for value, status in [("invalid", 400), ("bytes=9-10", 416)]:
        error = read(client, asset, Range=value)
        assert error.status_code == status
        assert "access-control-allow-origin" not in error.headers
        assert error.headers["cache-control"] == "no-cache"

    async def broken(*_):
        raise OSError(f"{cap} private-header")

    monkeypatch.setattr(SingleRangeFileResponse, "__call__", broken)
    failed = read(client, asset, Referer=f"https://pages.test{cap}")
    assert failed.status_code == 500 and failed.text == "Pages unavailable"
    assert "access-control-allow-origin" not in failed.headers
    assert cap not in caplog.text and "private-header" not in caplog.text


def test_deletion_revokes_new_reads_but_keeps_stream_pinned(client, monkeypatch):
    stable = publish(client)
    cap = read(client, stable).headers["location"]
    started, proceed = Event(), Event()
    original = SingleRangeFileResponse.__call__

    async def pause(self, *args):
        from anyio import to_thread

        started.set()
        assert await to_thread.run_sync(proceed.wait, 5)
        assert self.path.exists()
        await original(self, *args)

    monkeypatch.setattr(SingleRangeFileResponse, "__call__", pause)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(read, client, cap + "dir/caf%C3%A9.js")
        try:
            assert started.wait(5)
            assert (
                client.delete(f"{_API}/pages/{stable.split('/')[2]}").status_code == 204
            )
            assert read(client, cap).status_code == 404
        finally:
            proceed.set()
        assert pending.result(timeout=5).content == b"abcdef"


@pytest.fixture
def tombstones(client, data_dir):
    def folder(name, parent_id=None):
        response = client.post(
            f"{_API}/folders", json={"name": name, "parent_id": parent_id}
        )
        assert response.status_code == 201, response.text
        return response.json()["id"]

    def upload(name, body, parent_id=None):
        response = client.post(
            f"{_API}/files",
            params={"folder": parent_id} if parent_id else {},
            files={"file": (name, body)},
        )
        assert response.status_code == 201, response.text
        return response.json()["id"]

    site = folder("site")
    hidden_root = folder("hidden-root")
    hidden_subdir = folder("hidden-subdir", site)
    index = upload("index.html", b"<h1>published</h1>", site)
    hidden_file = upload("hidden.html", b"<h1>hidden</h1>", site)
    hidden_child = upload("child.txt", b"hidden child", hidden_subdir)
    hidden_flat = upload("hidden-root.txt", b"hidden root")
    response = client.post(
        f"{_API}/pages/from-artifact",
        json={"artifact_id": hidden_file, "title": "Published"},
    )
    assert response.status_code == 201, response.text
    page = response.json()["id"]
    preview = read(client, f"/a/{hidden_file}/").headers["location"]
    with closing(sqlite3.connect(data_dir / "artifacts.db")) as db, db:
        # The name index triggers call casefold, as every release's connection registers it.
        db.create_function("casefold", 1, str.casefold, deterministic=True)
        # Install just the synthetic read fixture on the unchanged predecessor too.
        for table, ids in (
            ("files", (hidden_file, hidden_child, hidden_flat)),
            ("folders", (hidden_root, hidden_subdir)),
        ):
            if "deleted_at" not in {
                row[1] for row in db.execute(f"PRAGMA table_info({table})")
            }:
                db.execute(f"ALTER TABLE {table} ADD COLUMN deleted_at TEXT")
            db.executemany(
                f"UPDATE {table} SET deleted_at = '2026-01-01T00:00:00Z' WHERE id = ?",
                [(id,) for id in ids],
            )
    return (
        site,
        hidden_root,
        hidden_subdir,
        index,
        hidden_file,
        hidden_flat,
        page,
        preview,
    )


def test_tombstones_are_absent_from_artifact_reads(client, tombstones):
    site, hidden_root, hidden_subdir, index, hidden_file, hidden_flat, _, _ = tombstones
    for params, ids, folders in (
        ({}, [index], [site]),
        ({"folder": ""}, [], [site]),
        ({"folder": site}, [index], []),
        ({"everywhere": 1}, [index], []),
        ({"everywhere": 1, "q": "hidden"}, [], []),
        ({"folder": site, "q": "INDEX", "limit": 1}, [index], []),
        ({"folder": site, "limit": 1, "offset": 1}, [], []),
    ):
        result = client.get(f"{_API}/files", params=params).json()
        assert [item["id"] for item in result["items"]] == ids, params
        assert [folder["id"] for folder in result["folders"]] == folders, params
        assert result["total"] == (1 if "offset" in params else len(ids)), params
        if params == {"everywhere": 1}:
            assert result["items"][0]["folder_path"] == [{"id": site, "name": "site"}]
    for folder in (hidden_root, hidden_subdir):
        for params in ({"folder": folder}, {"folder": folder, "everywhere": 1}):
            assert client.get(f"{_API}/files", params=params).status_code == 404
    for id in (hidden_file, hidden_flat):
        path = f"{_API}/files/{id}"
        assert client.get(path).status_code == 404
        assert client.get(f"{path}/raw").status_code == 404
        assert client.head(f"{path}/raw").status_code == 404
        assert (
            client.get(
                f"{path}/raw?download=1", headers={"Range": "bytes=0-3"}
            ).status_code
            == 404
        )
        assert client.patch(path, json={"folder_id": None}).status_code == 404


def test_tombstones_hide_previews_but_not_published_pages(client, tombstones):
    site, _, hidden_subdir, _, hidden_file, _, page, preview = tombstones
    for path in (f"/a/{hidden_file}", f"/a/{hidden_file}/", preview):
        assert read(client, path).status_code == 404, path
        assert read(client, path, method="HEAD", range="bytes=0-3").status_code == 404
    page_path = read(client, f"/p/{page}/").headers["location"]
    assert read(client, page_path).content == b"<h1>hidden</h1>"
    assert client.get(f"{_API}/pages/{page}").status_code == 200
    assert page in {row["id"] for row in client.get(f"{_API}/pages").json()}
    for source, body in (
        ("artifact", {"artifact_id": hidden_file}),
        ("folder", {"folder_id": hidden_subdir}),
    ):
        assert (
            client.post(
                f"{_API}/pages/from-{source}", json={**body, "title": "Hidden"}
            ).status_code
            == 404
        )
        assert (
            client.put(f"{_API}/pages/{page}/from-{source}", json=body).status_code
            == 404
        )
    for method, path in (
        (client.post, f"{_API}/pages/from-folder"),
        (client.put, f"{_API}/pages/{page}/from-folder"),
    ):
        body = {"folder_id": site}
        if method == client.post:
            body["title"] = "Active"
        result = method(path, json=body)
        assert result.status_code in (200, 201), result.text
        token = read(client, f"/p/{result.json()['id']}/").headers["location"]
        assert read(client, token).content == b"<h1>published</h1>"
        for hidden_path in ("hidden.html", "hidden-subdir/child.txt"):
            assert read(client, token + hidden_path).status_code == 404


def test_startup_does_not_backfill_tombstoned_html(legacy_db, data_dir):
    id = "f" * 32
    body = b"<base href='/'>"
    blob = legacy_artifact(legacy_db, data_dir, id, "hidden.html", body)
    with legacy_db:
        legacy_db.execute("ALTER TABLE files ADD COLUMN deleted_at TEXT")
        legacy_db.execute("UPDATE files SET deleted_at = '2026-01-01T00:00:00Z'")
    with TestClient(app) as client:
        assert client.get(f"{_API}/files/{id}").status_code == 404
    assert (
        legacy_db.execute("SELECT count(*) FROM artifact_previews").fetchone()[0] == 0
    )
    assert blob.read_bytes() == body
