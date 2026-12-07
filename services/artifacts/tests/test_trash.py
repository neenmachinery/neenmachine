import json
import logging
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from nm_core.config import log_dir
from nm_core.db import connect
from nm_core.manifest import load_manifest
from nm_core.pages import PAGES_DISPATCH
from nm_svc_artifacts import app as artifacts_app
from nm_svc_artifacts.storage import Storage

_API = "/artifacts/api"
_DISPATCH = {PAGES_DISPATCH: "1"}
_MANIFEST = Path(__file__).resolve().parents[1] / "service.toml"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_PAGES_ORIGIN", "https://pages.test:10000")
    monkeypatch.delenv("NM_ARTIFACTS_DIR", raising=False)
    with TestClient(artifacts_app.app) as client:
        yield client


@pytest.fixture
def db(client):
    # The app's connection belongs to its storage thread.
    with closing(connect("artifacts")) as db:
        yield db


def blob(client, sha):
    return artifacts_app.api.state.storage.blob_path(sha)


def folder(client, name, parent_id=None):
    response = client.post(
        f"{_API}/folders", json={"name": name, "parent_id": parent_id}
    )
    assert response.status_code == 201, response.text
    return response.json()


def upload(client, name, data, folder_id=None):
    response = client.post(
        f"{_API}/files",
        params={"folder": folder_id} if folder_id else {},
        files={"file": (name, data)},
    )
    assert response.status_code == 201, response.text
    return response.json()


def trash(client, kind, id):
    response = client.delete(f"{_API}/{kind}/{id}")
    assert response.status_code == 200, response.text
    return response.json()


def restore(client, batch):
    response = client.post(f"{_API}/trash/{batch}/restore")
    assert response.status_code == 200, response.text
    return response.json()


def trash_ids(client, **params):
    return [
        entry["id"]
        for entry in client.get(f"{_API}/trash", params=params).json()["items"]
    ]


def page_read(client, page_id, path=""):
    location = client.get(f"/p/{page_id}/", headers=_DISPATCH, follow_redirects=False)
    if location.status_code != 302:
        return location.status_code
    return client.get(
        location.headers["location"] + path, headers=_DISPATCH, follow_redirects=False
    ).content


def test_trash_entry_restore_and_purge_through_api(client):
    box = folder(client, "box")
    inner = folder(client, "inner", box["id"])
    file = upload(client, "a.txt", b"one", inner["id"])
    entry = trash(client, "folders", box["id"])
    assert entry["root_type"] == "folder" and entry["name"] == "box"
    assert (entry["folders"], entry["files"], entry["size"], entry["path"]) == (
        2,
        1,
        3,
        [],
    )
    assert "purge_at" not in entry
    assert (
        client.get(f"{_API}/files", params={"folder": inner["id"]}).status_code == 404
    )
    assert client.get(f"{_API}/files/{file['id']}").status_code == 404
    assert client.get(f"{_API}/files").json()["folders"] == []
    assert trash_ids(client, q="BO") == [entry["id"]]
    assert trash_ids(client, q="inner") == []
    # A trashed folder does not reserve its name; active names stay unique.
    again = folder(client, "box")
    duplicate = client.post(f"{_API}/folders", json={"name": "box"})
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"] == "A folder with that name already exists here"
    again_entry = trash(client, "folders", again["id"])
    assert client.delete(f"{_API}/trash/{again_entry['id']}").status_code == 204

    restored = restore(client, entry["id"])
    assert restored == {
        "root_type": "folder",
        "id": box["id"],
        "name": "box",
        "renamed_from": None,
        "parent_id": None,
        "path": [],
    }
    assert client.get(f"{_API}/files/{file['id']}").json()["folder_id"] == inner["id"]
    assert client.post(f"{_API}/trash/{entry['id']}/restore").status_code == 404

    file_entry = trash(client, "files", file["id"])
    assert file_entry["kind"] == "text"
    assert file_entry["path"] == [
        {"id": box["id"], "name": "box"},
        {"id": inner["id"], "name": "inner"},
    ]
    assert client.delete(f"{_API}/trash/{file_entry['id']}").status_code == 204
    assert not blob(client, file["sha256"]).exists()
    assert client.delete(f"{_API}/trash/{file_entry['id']}").status_code == 404
    assert trash_ids(client) == []


def test_nested_batches_restore_and_purge_independently(client, db):
    parent = folder(client, "parent")
    child = folder(client, "child", parent["id"])
    kept = upload(client, "kept.txt", b"kept", parent["id"])
    inside = upload(client, "inside.txt", b"inside", child["id"])
    older = trash(client, "folders", child["id"])
    newer = trash(client, "folders", parent["id"])
    assert (newer["folders"], newer["files"]) == (1, 1), "only active rows join"
    assert trash_ids(client) == [newer["id"], older["id"]]
    assert older["path"] == [{"id": parent["id"], "name": "parent"}]
    before = db.execute(
        "SELECT deleted_at, trash_batch_id FROM files WHERE id = ?", (inside["id"],)
    ).fetchone()
    assert tuple(before) == (older["deleted_at"], older["id"])

    conflict = client.delete(f"{_API}/trash/{newer['id']}")
    assert conflict.status_code == 409, "an ancestor cannot purge before its child"
    restore(client, newer["id"])
    assert client.get(f"{_API}/files/{kept['id']}").status_code == 200
    assert client.get(f"{_API}/files/{inside['id']}").status_code == 404
    assert trash_ids(client) == [older["id"]]
    assert tuple(
        db.execute(
            "SELECT deleted_at, trash_batch_id FROM folders WHERE id = ?",
            (child["id"],),
        ).fetchone()
    ) == (older["deleted_at"], older["id"])

    newer = trash(client, "folders", parent["id"])
    with db:
        db.execute(
            "UPDATE artifact_trash_batches SET deleted_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00.000000Z", older["id"]),
        )
        db.execute(
            "UPDATE artifact_trash_batches SET deleted_at = ? WHERE id = ?",
            ("2000-01-02T00:00:00.000000Z", newer["id"]),
        )
    assert artifacts_app.purge_trash() == {"purged": 2, "failed": 0}
    assert db.execute("SELECT count(*) FROM folders").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM files").fetchone()[0] == 0
    for file in (kept, inside):
        assert not blob(client, file["sha256"]).exists()


def test_scheduled_purge_frees_only_batches_past_thirty_days(client, db):
    assert [(j.name, j.target) for j in load_manifest(_MANIFEST).schedule] == [
        ("purge-trash", "nm_svc_artifacts.app:purge_trash")
    ]
    due, recent = upload(client, "due.txt", b"due"), upload(client, "new.txt", b"new")
    now = datetime.now(UTC)
    for file, age in (
        (due, timedelta(days=30, minutes=1)),
        (recent, timedelta(days=29, hours=23)),
    ):
        batch = trash(client, "files", file["id"])["id"]
        with db:
            db.execute(
                "UPDATE artifact_trash_batches SET deleted_at = ? WHERE id = ?",
                ((now - age).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), batch),
            )
    assert artifacts_app.purge_trash() == {"purged": 1, "failed": 0}
    rows = [r[0] for r in db.execute("SELECT id FROM files")]
    assert rows == [recent["id"]], "only the batch past 30 days loses its rows"
    assert not blob(client, due["sha256"]).exists()
    assert blob(client, recent["sha256"]).exists(), "a recent batch keeps its blob"


def test_purge_trash_waits_for_due_batches_and_reports_conflicts(tmp_path, caplog):
    with closing(sqlite3.connect(tmp_path / "artifacts.db")) as db:
        store = Storage(db, tmp_path / "blobs")
        parent = store.create_folder("parent", None)["id"]
        child = store.create_folder("child", parent)["id"]
        store.trash_folder(child)
        store.trash_folder(parent)
        now = datetime.now(UTC)
        assert store.purge_trash(now) == {"purged": 0, "failed": 0}, (
            "nothing is due yet"
        )
        # Out of order on purpose: the ancestor cannot purge before its child.
        with db:
            db.execute(
                "UPDATE artifact_trash_batches SET deleted_at = '2000-01-01T00:00:00.000000Z' WHERE root_id = ?",
                (parent,),
            )
        assert store.purge_trash(now) == {"purged": 0, "failed": 1}
        assert "Cannot purge trash batch" in caplog.text
        # The child goes first in the same run; the ancestor is retried on the next run.
        assert store.purge_trash(now + timedelta(days=31)) == {"purged": 1, "failed": 1}
        assert store.purge_trash(now + timedelta(days=31)) == {"purged": 1, "failed": 0}
        assert db.execute("SELECT count(*) FROM folders").fetchone()[0] == 0


def test_restore_is_atomic(tmp_path):
    with closing(sqlite3.connect(tmp_path / "artifacts.db")) as db:
        store = Storage(db, tmp_path / "blobs")
        box = store.create_folder("box", None)["id"]
        store.create_folder("inner", box)
        batch = store.trash_folder(box)["id"]
        before = list(db.iterdump())

        def fail_last_write(action, table, *_):
            if action == sqlite3.SQLITE_DELETE and table == "artifact_trash_batches":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db.set_authorizer(fail_last_write)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            store.restore(batch)
        db.set_authorizer(None)
        assert list(db.iterdump()) == before
        assert store.restore(batch)["name"] == "box"


def test_only_folder_sibling_collisions_rename(client):
    folder(client, "docs")
    long = "x" * 100
    folder(client, long)
    restored = []
    for n in range(2):
        holder = folder(client, f"holder {n}")
        docs = folder(client, "docs", holder["id"])
        long_child = folder(client, long, holder["id"])
        batches = [
            trash(client, "folders", id)["id"] for id in (docs["id"], long_child["id"])
        ]
        trash(client, "folders", holder["id"])
        restored += [restore(client, batch) for batch in batches]
    assert [
        (r["name"], r["renamed_from"], r["parent_id"], r["path"]) for r in restored
    ] == [
        ("docs (restored)", "docs", None, []),
        ("x" * 89 + " (restored)", long, None, []),
        ("docs (restored 2)", "docs", None, []),
        ("x" * 87 + " (restored 2)", long, None, []),
    ]
    assert all(len(r["name"]) <= 100 for r in restored)

    holder = folder(client, "holder")
    drafts = folder(client, "drafts", holder["id"])
    batch = trash(client, "folders", drafts["id"])["id"]
    folder(client, "drafts", holder["id"])
    back = restore(client, batch)
    assert (back["name"], back["renamed_from"], back["parent_id"]) == (
        "drafts (restored)",
        "drafts",
        holder["id"],
    ), "restore into an occupied slot in the original folder renames"

    box = folder(client, "box")
    first = upload(client, "same.txt", b"1", box["id"])
    second = upload(client, "same.txt", b"2", box["id"])
    for file in (first, second):
        batch = trash(client, "files", file["id"])["id"]
        assert restore(client, batch) == {
            "root_type": "file",
            "id": file["id"],
            "name": "same.txt",
            "renamed_from": None,
            "parent_id": box["id"],
            "path": [{"id": box["id"], "name": "box"}],
        }
    batch = trash(client, "files", first["id"])["id"]
    trash(client, "folders", box["id"])
    result = restore(client, batch)
    assert (result["name"], result["parent_id"]) == ("same.txt", None), (
        "a file whose folder is in Trash restores to the top level unchanged"
    )


def publish(client, path, body):
    response = client.post(f"{_API}/pages/{path}", json=body)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_pages_stay_independent_of_artifact_trash(client, db):
    html = b"<h1>published</h1>"
    source = upload(client, "source.html", html)
    page = publish(
        client, "from-artifact", {"artifact_id": source["id"], "title": "live"}
    )
    revoked = publish(
        client, "from-artifact", {"artifact_id": source["id"], "title": "gone"}
    )
    assert client.delete(f"{_API}/pages/{revoked}").status_code == 204
    preview = client.get(
        f"/a/{source['id']}/", headers=_DISPATCH, follow_redirects=False
    )
    assert preview.status_code == 302

    batch = trash(client, "files", source["id"])["id"]
    assert page_read(client, page) == html
    restore(client, batch)
    assert page_read(client, revoked) == 404, "restore never revives a revoked page"
    assert (
        client.get(
            f"/a/{source['id']}/", headers=_DISPATCH, follow_redirects=False
        ).status_code
        == 302
    )

    batch = trash(client, "files", source["id"])["id"]
    assert client.delete(f"{_API}/trash/{batch}").status_code == 204
    assert page_read(client, page) == html, "the page keeps its own snapshot"
    assert blob(client, source["sha256"]).exists(), (
        "page_assets still reference the bytes"
    )
    assert db.execute("SELECT count(*) FROM artifact_previews").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM page_snapshots").fetchone()[0] == 1
    assert client.delete(f"{_API}/pages/{page}").status_code == 204
    assert not blob(client, source["sha256"]).exists()


def test_scheduler_log_lines_land_in_artifacts_log(client):
    # Receipts from `bin/nm runs` point at <service>.log for failed purges.
    logging.getLogger("nm_core.scheduler").error("purge_trash probe")
    lines = (log_dir() / "artifacts.log").read_text().splitlines()
    assert json.loads(lines[-1])["message"] == "purge_trash probe"
