import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from nm_svc_artifacts.app import app

_FILES = "/artifacts/api/files"
_FOLDERS = "/artifacts/api/folders"


@pytest.fixture
def blob_root(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("NM_ARTIFACTS_DIR", raising=False)
    monkeypatch.setenv("NM_ARTIFACTS_MAX_BYTES", "32")
    return tmp_path / "artifacts" / "blobs"


@pytest.fixture
def artifacts(blob_root):
    with TestClient(app) as client:
        yield client, blob_root


def upload(client, filename, data, *, name=None, mime="application/octet-stream"):
    response = client.post(
        _FILES,
        files={"file": (filename, data, mime)},
        data={"name": name} if name is not None else None,
    )
    assert response.status_code == 201, response.text
    return response.json()


@pytest.mark.parametrize(
    ("filename", "name", "expected"),
    [
        ("unused", "../../outside\\nested/fo\x00\x0bo\u202e.txt", "foo.txt"),
        ("../../outside.txt", None, "outside.txt"),
        ("unused", "a" * 300, "a" * 255),
        ("unused", "outside／nested∕" + "表" * 100 + ".txt", "表" * 83 + ".txt"),
    ],
)
def test_filename_is_display_only(artifacts, filename, name, expected):
    client, root = artifacts
    record = upload(client, filename, b"test", name=name)
    sha = sha256(b"test").hexdigest()
    path = root / sha[:2] / sha
    assert record["name"] == expected
    assert set(root.rglob("*")) == {path.parent, path}
    assert path.read_bytes() == b"test"
    assert not (root.parent.parent / "outside.txt").exists()


def test_limit_stops_before_remaining_chunks_and_cleans_up(artifacts):
    client, root = artifacts
    boundary = b"chunked-test"

    def body():
        yield b'--chunked-test\r\nContent-Disposition: form-data; name="file"; filename="large.txt"\r\n\r\n'
        yield b"x" * 32
        assert len(list(root.glob(".upload-*"))) == 1
        yield b"y"
        raise AssertionError("the handler kept reading after reaching the size cap")

    # TestClient buffers request bodies itself. Drive ASGI receive directly so
    # the test can tell whether the handler asks for the next chunk.
    messages = []
    chunks = iter(body())

    async def receive():
        return {"type": "http.request", "body": next(chunks), "more_body": True}

    async def send(message):
        messages.append(message)

    assert client.portal is not None
    client.portal.call(
        app,
        {
            "type": "http",
            "method": "POST",
            "path": _FILES,
            "headers": [
                (b"content-type", b"multipart/form-data; boundary=" + boundary)
            ],
            "query_string": b"",
        },
        receive,
        send,
    )
    assert messages[0]["status"] == 413
    assert b"32 byte limit" in messages[1]["body"]
    assert list(root.iterdir()) == []
    assert upload(client, "fits.txt", b"x" * 32)["size"] == 32


@pytest.mark.parametrize(
    ("filename", "mime", "kind"),
    [
        ("example.html", "text/plain; charset=utf-8", "text"),
        ("example.svg", "image/svg+xml", "image"),
    ],
)
def test_raw_headers(artifacts, filename, mime, kind):
    client, _ = artifacts
    record = upload(client, filename, b"hello", mime="image/jpeg")
    assert record["kind"] == kind
    for url, headers, status, body in (
        (record["raw_url"], {}, 200, b"hello"),
        (record["download_url"], {}, 200, b"hello"),
        (record["raw_url"], {"Range": "bytes=1-2"}, 206, b"el"),
        (record["raw_url"], {"Range": "bytes=1-2,10-11"}, 200, b"hello"),
        (record["raw_url"], {"Range": "bytes=10-11"}, 416, None),
    ):
        response = client.get(url, headers=headers)
        assert response.status_code == status
        assert response.headers.get("x-content-type-options") == "nosniff"
        assert response.headers.get("content-security-policy") == "sandbox"
        assert response.headers["accept-ranges"] == "bytes"
        if body is None:
            assert response.headers["content-type"] == "application/json"
            assert response.headers["content-range"] == "bytes */5"
            assert response.json() == {"detail": "Range not satisfiable"}
            assert "cache-control" not in response.headers
            continue
        assert response.content == body
        # Content is fixed per id, so viewer preloads are served from the cache.
        assert (
            response.headers["cache-control"] == "private, max-age=31536000, immutable"
        )
        assert response.headers["content-type"] == mime
        assert response.headers["content-length"] == str(len(body))
        assert (
            response.headers["content-disposition"]
            == f"attachment; filename*=UTF-8''{filename}"
        )


def test_raw_head_matches_get_without_body(artifacts):
    client, _ = artifacts
    record = upload(client, "notes.txt", b"hello", mime="text/plain")
    for url in (record["raw_url"], record["download_url"]):
        get = client.get(url)
        head = client.head(url)
        assert head.status_code == 200, head.text
        assert head.content == b""
        assert head.headers == get.headers


def test_generic_type_text_file_previews_as_text(artifacts):
    client, _ = artifacts
    record = upload(client, "server.log", b"started")
    assert record["kind"] == "text"
    response = client.get(record["raw_url"])
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert upload(client, "data.bin", b"x")["kind"] == "other"


def test_raw_error_headers(artifacts):
    client, _ = artifacts
    for method in ("GET", "HEAD"):
        response = client.request(method, f"{_FILES}/missing/raw")
        assert response.status_code == 404
        assert response.headers.get("x-content-type-options") == "nosniff"
        assert response.headers.get("content-security-policy") == "sandbox"
        assert "cache-control" not in response.headers


def test_shared_blob_is_deleted_after_last_record(artifacts):
    client, root = artifacts
    first = upload(client, "first.txt", b"same bytes")
    second = upload(client, "second.txt", b"same bytes")
    assert first["id"] != second["id"]
    assert first["sha256"] == second["sha256"]
    sha = first["sha256"]
    path = root / sha[:2] / sha
    assert set(root.rglob("*")) == {path.parent, path}
    assert client.delete(f"{_FILES}/{first['id']}").status_code == 204
    assert client.get(first["raw_url"]).status_code == 404
    assert client.get(second["raw_url"]).content == b"same bytes"
    assert client.delete(f"{_FILES}/{second['id']}").status_code == 204
    assert not path.exists()


def test_startup_recovery(blob_root, caplog, monkeypatch):
    with TestClient(app) as client:
        kept = upload(client, "kept.txt", b"keep me")
        missing = upload(client, "missing.txt", b"lost blob")

    sha = kept["sha256"]
    retained = blob_root / sha[:2] / sha
    missing_sha = missing["sha256"]
    (blob_root / missing_sha[:2] / missing_sha).unlink()
    temp = blob_root / ".upload-abcdefgh"
    orphan = retained.with_name(sha[:2] + "0" * 62)
    blocked = retained.with_name(sha[:2] + "1" * 62)
    unrelated = retained.with_name("notes.txt")
    for path in (temp, orphan, blocked, unrelated):
        path.write_bytes(b"test data")

    unlink = Path.unlink

    def deny_one_unlink(path, *args, **kwargs):
        if path == blocked:
            raise PermissionError(path)
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny_one_unlink)
    with TestClient(app) as client:
        assert not temp.exists()
        assert not orphan.exists()
        assert client.get(kept["raw_url"]).content == b"keep me"
        assert unrelated.read_bytes() == b"test data"
        response = client.get(f"{_FILES}/{missing['id']}")
        assert response.status_code == 200
        assert response.json() == missing
        assert f"Missing blob {missing_sha} for artifact {missing['id']}" in caplog.text


def create_folder(client, name, parent_id=None):
    response = client.post(_FOLDERS, json={"name": name, "parent_id": parent_id})
    assert response.status_code == 201, response.text
    return response.json()


@pytest.mark.parametrize(
    "name",
    [
        "",
        "a" * 101,
        "a/b",
        " leading",
        "trailing ",
        ".",
        "..",
        "a\x00b",
        "a\x85b",
        "a\u202eb",
    ],
)
def test_folder_name_validation(artifacts, name):
    client, _ = artifacts
    assert client.post(_FOLDERS, json={"name": name}).status_code == 422
    folder = create_folder(client, "é" * 100)
    assert (
        client.patch(f"{_FOLDERS}/{folder['id']}", json={"name": name}).status_code
        == 422
    )
    assert client.get(_FILES, params={"folder": ""}).json()["folders"] == [folder]


def test_folder_conflicts_and_moves(artifacts):
    client, _ = artifacts
    parent = create_folder(client, "boxes")
    url = f"{_FOLDERS}/{parent['id']}"
    child = create_folder(client, "boxes", parent["id"])
    assert client.post(_FOLDERS, json={"name": "boxes"}).status_code == 409
    create_folder(client, "caf\u00e9")
    nfd = client.post(_FOLDERS, json={"name": "cafe\u0301"})
    assert nfd.status_code == 409, "NFD name duplicates its NFC sibling"
    assert client.delete(url).status_code == 409
    for target in (parent, child):
        assert client.patch(url, json={"parent_id": target["id"]}).status_code == 409
    child_url = f"{_FOLDERS}/{child['id']}"
    assert client.patch(child_url, json={"parent_id": None}).status_code == 409
    renamed = client.patch(child_url, json={"name": "archive", "parent_id": None})
    assert renamed.status_code == 200
    assert renamed.json() == {**child, "name": "archive", "parent_id": None}
    assert client.delete(url).status_code == 204


def test_upload_and_move_between_folders(artifacts):
    client, root = artifacts
    parent = create_folder(client, "docs")
    child = create_folder(client, "drafts", parent["id"])
    folder_id = child["id"]
    folder_url = f"{_FOLDERS}/{folder_id}"
    file = upload(client, "report.txt", b"first")
    response = client.post(
        _FILES, params={"folder": folder_id}, files={"file": ("report2.txt", b"second")}
    )
    assert response.status_code == 201
    nested = response.json()
    assert nested["folder_id"] == folder_id
    assert client.delete(folder_url).status_code == 409
    assert client.get(_FILES, params={"folder": parent["id"]}).json()["folders"] == [
        child
    ]
    path = [{"id": folder["id"], "name": folder["name"]} for folder in (parent, child)]
    scoped = client.get(_FILES, params={"folder": folder_id, "q": "REPORT"}).json()
    assert scoped == {
        "folders": [],
        "path": path,
        "items": [nested],
        "total": 1,
        "limit": 50,
        "offset": 0,
    }
    assert client.get(_FILES, params={"folder": "", "q": "report"}).json()["items"] == [
        file
    ]
    assert client.get(_FILES, params={"limit": 1}).json()["items"] == [nested]
    everywhere = client.get(
        _FILES,
        params={"folder": folder_id, "everywhere": "1", "q": "report", "limit": 1},
    ).json()
    assert everywhere["items"] == [{**nested, "folder_path": path}]
    assert everywhere["total"] == 2
    blobs = set(root.rglob("*"))
    response = client.patch(f"{_FILES}/{file['id']}", json={"folder_id": folder_id})
    assert response.status_code == 200
    assert response.json() == {**file, "folder_id": folder_id}
    assert client.get(
        _FILES, params={"folder": folder_id, "limit": 1, "offset": 1}
    ).json()["items"] == [response.json()]
    for item in (file, nested):
        moved = client.patch(f"{_FILES}/{item['id']}", json={"folder_id": None})
        assert moved.status_code == 200
        assert moved.json()["folder_id"] is None
    assert set(root.rglob("*")) == blobs
    assert client.delete(folder_url).status_code == 204
    assert (
        client.post(
            _FILES,
            params={"folder": folder_id},
            files={"file": ("missing.txt", b"third")},
        ).status_code
        == 404
    )
    assert set(root.rglob("*")) == blobs


def test_startup_migrates_old_artifacts_in_place(blob_root):
    data = b"legacy"
    digest = sha256(data).hexdigest()
    blob = blob_root / digest[:2] / digest
    blob.parent.mkdir(parents=True)
    blob.write_bytes(data)
    records = [
        ("a" * 32, "old.txt", "text/plain", len(data), digest, "2026-01-01T00:00:00Z"),
        (
            "b" * 32,
            "older.txt",
            "text/plain",
            len(data),
            digest,
            "2026-01-01T00:00:00Z",
        ),
    ]
    with closing(sqlite3.connect(blob_root.parent / "artifacts.db")) as db, db:
        db.execute("""CREATE TABLE files (id TEXT PRIMARY KEY, name TEXT NOT NULL,
            mime TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL)""")
        db.execute("CREATE INDEX files_sha256 ON files (sha256)")
        db.executemany("INSERT INTO files VALUES (?, ?, ?, ?, ?, ?)", records)

    for _ in range(2):
        with TestClient(app) as client:
            response = client.get(_FILES, params={"folder": ""})
            assert response.status_code == 200
            listing = response.json()
            assert listing["total"] == len(records)
            for artifact, record in zip(
                listing["items"], reversed(records), strict=True
            ):
                assert (
                    tuple(
                        artifact[key]
                        for key in (
                            "id",
                            "name",
                            "mime",
                            "size",
                            "sha256",
                            "created_at",
                        )
                    )
                    == record
                )
                assert artifact["folder_id"] is None
                assert client.get(artifact["raw_url"]).content == data
