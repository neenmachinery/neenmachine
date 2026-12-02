import re
import sqlite3
import zipfile
from base64 import urlsafe_b64decode
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from stat import S_IFLNK
from struct import pack_into
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import pytest
from nm_svc_artifacts import pages
from nm_svc_artifacts.pages import (
    ArtifactSource,
    FolderSource,
    InvalidBundle,
    PagePublisher,
    UploadSource,
)
from nm_svc_artifacts.storage import Storage


@pytest.fixture
def store(tmp_path):
    with closing(sqlite3.connect(tmp_path / "artifacts.db")) as db:
        yield Storage(db, tmp_path / "blobs")


def html(data=b"<h1>hello</h1>"):
    return UploadSource("report.HTM", BytesIO(data))


def bundle(*entries):
    source = UploadSource("site.zip", BytesIO())
    with ZipFile(source.file, "w", compression=ZIP_DEFLATED) as zip_:
        for name, data in entries:
            zip_.writestr(name, data)
    return source


def artifact(store, name, data, folder_id=None):
    with store.stage() as file:
        file.write(data)
        return store.add(
            file,
            name,
            "application/octet-stream",
            len(data),
            sha256(data).hexdigest(),
            folder_id,
        )


def read(publisher, token, path="index.html"):
    with publisher.open_snapshot(token, path) as pinned:
        if pinned is not None:
            asset, blob, _ = pinned
            return asset["mime"], blob.read_bytes()


def test_capabilities_address_exact_immutable_snapshots(store):
    publisher = PagePublisher(store)
    first = publisher.create_snapshot(html())
    second = publisher.create_snapshot(html())
    assert first.id != second.id and first.token != second.token
    for snapshot in (first, second):
        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", snapshot.token)
        assert len(urlsafe_b64decode(snapshot.token + "=")) == 32
        assert read(publisher, snapshot.token) == ("text/html", b"<h1>hello</h1>")
    for token in (first.token + "=", first.token[:42], "/" + first.token[1:]):
        assert read(publisher, token) is None
    for path in ("./index.html", "INDEX.HTML", "%69ndex.html", "index.html/", ""):
        assert read(publisher, first.token, path) is None
    assert publisher.delete_snapshot(first.id)
    assert not publisher.delete_snapshot(first.id)
    assert read(publisher, first.token) is None
    assert read(publisher, second.token) == ("text/html", b"<h1>hello</h1>")


def test_zip_snapshot_uses_exact_paths_and_extension_types(store):
    source = bundle(
        ("index.html", b"site"),
        ("static/", b""),
        ("static/app.mjs", b"export {}"),
        ("café.HTM", b"other document"),
        ("__MACOSX/._index.html", b"metadata"),
        ("static/.DS_Store", b"metadata"),
    )
    publisher = PagePublisher(store)
    snapshot = publisher.create_snapshot(source)
    assert read(publisher, snapshot.token) == ("text/html", b"site")
    assert read(publisher, snapshot.token, "static/app.mjs") == (
        "text/javascript",
        b"export {}",
    )
    assert read(publisher, snapshot.token, "café.HTM") == (
        "text/html",
        b"other document",
    )
    assert read(publisher, snapshot.token, "__MACOSX/._index.html") is None
    assert read(publisher, snapshot.token, "static/.DS_Store") is None


@pytest.mark.parametrize(
    "path",
    [
        "/x",
        "C:/x",
        "a/../x",
        "./x",
        "a//x",
        r"a\x",
        "a%2fx",
        "a%5cx",
        "a\x1f",
        "cafe\u0301",
        "a" * 513,
        "a/" * 20 + "b",
    ],
)
def test_zip_rejects_unsafe_paths_without_leaving_partial_snapshot(store, path):
    with pytest.raises(InvalidBundle, match="Unsafe bundle path"):
        PagePublisher(store).create_snapshot(
            bundle(("index.html", b"new"), (path, b"x"))
        )
    assert not any(entry.is_file() for entry in store.root.rglob("*"))


def test_rejects_ambiguous_folder_and_archive_trees(store):
    publisher = PagePublisher(store)
    root = store.create_folder("root", None)["id"]
    artifact(store, "index.html", b"first", root)
    artifact(store, "index.html", b"second", root)
    with pytest.raises(InvalidBundle, match="Duplicate bundle path"):
        publisher.create_snapshot(FolderSource(root))
    with pytest.raises(InvalidBundle, match="conflicts with a directory"):
        publisher.create_snapshot(
            bundle(("index.html", b"root"), ("a/b", b"child"), ("a", b"file"))
        )
    with pytest.warns(UserWarning, match="Duplicate name"):
        duplicate = bundle(("index.html", b"first"), ("index.html", b"second"))
    with pytest.raises(InvalidBundle, match="Duplicate bundle path"):
        publisher.create_snapshot(duplicate)


def test_rejects_missing_root_base_and_zip_symlink(store):
    publisher = PagePublisher(store)
    with pytest.raises(InvalidBundle, match="root index.html"):
        publisher.create_snapshot(bundle(("dist/index.html", b"site")))
    base = (" " * 32766 + "<BaSe href='/'>").encode("utf-16-le")
    with pytest.raises(InvalidBundle, match="<base>"):
        publisher.create_snapshot(html(base))
    link = ZipInfo("link")
    link.create_system = 3
    link.external_attr = (S_IFLNK | 0o777) << 16
    with pytest.raises(InvalidBundle, match="ZIP entry"):
        publisher.create_snapshot(
            bundle(("index.html", b"site"), (link, b"index.html"))
        )
    with pytest.raises(InvalidBundle, match="Invalid ZIP archive"):
        publisher.create_snapshot(UploadSource("bundle.zip", BytesIO(b"invalid")))


@pytest.mark.parametrize(
    ("limit", "source", "match"),
    [
        ("MAX_ARCHIVE_BYTES", lambda: bundle(("index.html", b"12345")), "ZIP exceeds"),
        ("MAX_ASSET_BYTES", lambda: html(b"12345"), "Asset exceeds"),
        (
            "MAX_SNAPSHOT_BYTES",
            lambda: bundle(("index.html", b"123"), ("a", b"45")),
            "Snapshot exceeds",
        ),
        (
            "MAX_FILES",
            lambda: bundle(("index.html", b""), *((str(i), b"") for i in range(4))),
            "Snapshot exceeds",
        ),
    ],
)
def test_bundle_limits(store, monkeypatch, limit, source, match):
    monkeypatch.setattr(pages, limit, 4)
    with pytest.raises(InvalidBundle, match=match):
        PagePublisher(store).create_snapshot(source())


def zip64_bundle(monkeypatch, *entries):
    # Force a ZIP64 end record without writing more than 65,535 entries.
    with monkeypatch.context() as patch:
        patch.setattr(zipfile, "ZIP_FILECOUNT_LIMIT", 0)
        source = bundle(*entries)
    assert source.file.getvalue()[-98:-94] == b"PK\x06\x06"
    return source


def test_valid_zip64_bundle(store, monkeypatch):
    source = zip64_bundle(monkeypatch, ("index.html", b"root"))
    publisher = PagePublisher(store)
    snapshot = publisher.create_snapshot(source)
    assert read(publisher, snapshot.token) == ("text/html", b"root")


@pytest.mark.parametrize("zip64", [False, True], ids=["classic", "zip64"])
def test_zip_counts_actual_directory_entries_before_zipfile_allocates(
    store, monkeypatch, zip64
):
    entries = (("index.html", b"root"), *((f"{i}/", b"") for i in range(2000)))
    source = zip64_bundle(monkeypatch, *entries) if zip64 else bundle(*entries)
    # Both end records claim one entry, but the directory contains 2,001 records.
    with source.file.getbuffer() as archive:
        assert archive[-22:-18] == b"PK\x05\x06"
        pack_into("<HH", archive, len(archive) - 14, 1, 1)
        if zip64:
            pack_into("<QQ", archive, len(archive) - 74, 1, 1)

    def unexpected_allocation(*args, **kwargs):
        pytest.fail(
            "ZipFile allocated an entry before checking the actual directory count"
        )

    monkeypatch.setattr(ZipInfo, "__init__", unexpected_allocation)
    with pytest.raises(InvalidBundle, match="ZIP has too many entries"):
        PagePublisher(store).create_snapshot(source)


def test_commit_failure_preserves_existing_records_and_bytes(store):
    publisher = PagePublisher(store)
    existing = publisher.create_snapshot(html(b"shared"))
    source = artifact(store, "shared.html", b"shared")
    store.db.executescript("""
        CREATE TABLE reject_commit (id REFERENCES page_snapshots(id) DEFERRABLE INITIALLY DEFERRED);
        CREATE TRIGGER reject_snapshot AFTER INSERT ON page_snapshots
        BEGIN INSERT INTO reject_commit VALUES ('missing'); END;
    """)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        publisher.create_snapshot(
            bundle(("index.html", b"shared"), ("new.txt", b"new bytes"))
        )
    assert read(publisher, existing.token) == ("text/html", b"shared")
    with store.pin(source["id"]) as (_, blob, _):
        assert blob.read_bytes() == b"shared"
        assert set(store.root.glob("*/*")) == {blob}
    assert store.db.execute("SELECT count(*) FROM page_snapshots").fetchone()[0] == 1


def test_shared_bytes_survive_recovery_source_deletion_and_active_reader(store):
    publisher = PagePublisher(store)
    root = store.create_folder("root", None)["id"]
    child = store.create_folder("assets", root)["id"]
    index = artifact(store, "index.html", b"same", root)
    script = artifact(store, "app.mjs", b"export {}", child)
    first = publisher.create_snapshot(FolderSource(root))
    second = publisher.create_snapshot(ArtifactSource(index["id"]))
    assert store.delete(index["id"])
    assert store.delete(script["id"])
    store.delete_folder(child)
    store.delete_folder(root)
    store.recover()
    assert read(publisher, first.token, "assets/app.mjs") == (
        "text/javascript",
        b"export {}",
    )
    assert publisher.delete_snapshot(first.id)
    with publisher.open_snapshot(second.token) as (_, path, _):
        assert publisher.delete_snapshot(second.id)
        assert read(publisher, second.token) is None
        store.recover()
        assert path.read_bytes() == b"same"
    assert not path.exists()


def test_artifact_delete_revokes_only_its_owned_preview(store):
    publisher = PagePublisher(store)
    source = artifact(store, "preview.html", b"shared")
    preview = publisher.create_snapshot(ArtifactSource(source["id"]))
    published = publisher.create_snapshot(ArtifactSource(source["id"]))
    # 1b will bind the preview in the upload transaction.
    with store.db:
        store.db.execute(
            "INSERT INTO artifact_previews VALUES (?, ?)", (source["id"], preview.id)
        )
    assert store.delete(source["id"])
    assert read(publisher, preview.token) is None
    assert read(publisher, published.token) == ("text/html", b"shared")
