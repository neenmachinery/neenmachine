import os
import re
import sqlite3
import zipfile
from base64 import urlsafe_b64decode
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from stat import S_IFLNK
from struct import pack_into
from threading import Event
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
from nm_svc_artifacts.storage import (
    PAGE_METADATA_COLUMNS,
    PAGE_STATE_COLUMNS,
    PAGE_VERSION_COLUMNS,
    Storage,
)


@pytest.fixture
def store(tmp_path):
    with closing(sqlite3.connect(tmp_path / "artifacts.db")) as db:
        yield Storage(db, tmp_path / "blobs")


def recover(store):
    stop = Event()
    store.recover(store.scan_recovery(stop), stop)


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
        return PagePublisher(store).add_artifact(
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
        BEGIN INSERT INTO reject_commit (id) VALUES ('missing'); END;
    """)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        publisher.create_snapshot(
            bundle(("index.html", b"shared"), ("new.txt", b"new bytes"))
        )
    assert read(publisher, existing.token) == ("text/html", b"shared")
    with store.pin(source["id"]) as (_, blob, _):
        assert blob.read_bytes() == b"shared"
        assert set(store.root.glob("*/*")) == {blob}
    assert store.db.execute("SELECT count(*) FROM page_snapshots").fetchone()[0] == 2


def test_recovery_does_not_stat_references_seen_in_scan(store, monkeypatch):
    kept = artifact(store, "kept.txt", b"shared")
    artifact(store, "duplicate.txt", b"shared")
    missing = artifact(store, "missing.txt", b"lost")
    kept_path = store.blob_path(kept["sha256"])
    store.blob_path(missing["sha256"]).unlink()
    stat = os.stat

    def no_reference_stat(path, *args, **kwargs):
        if not isinstance(path, int):
            assert Path(os.fsdecode(path)) != kept_path
        return stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", no_reference_stat)
        recover(store)


@pytest.mark.parametrize("linked_shard", [False, True])
def test_recovery_keeps_symlinks_and_counts_readable_targets(
    store, tmp_path, caplog, linked_shard
):
    kept = artifact(store, "kept.txt", b"shared")
    missing = artifact(store, "missing.txt", b"lost")
    kept_path = store.blob_path(kept["sha256"])
    missing_path = store.blob_path(missing["sha256"])
    missing_path.unlink()
    missing_path.symlink_to(tmp_path / "absent")
    target = tmp_path / "target"
    if linked_shard:
        kept_path.parent.rename(target)
        kept_path.parent.symlink_to(target, target_is_directory=True)
    else:
        kept_path.rename(target)
        kept_path.symlink_to(target)
    orphan_name = kept_path.parent.name + "0" * 62
    orphan = kept_path.with_name(orphan_name)
    if linked_shard:
        orphan.write_bytes(b"leave this alone")
    else:
        orphan.symlink_to(target)
    upload_link = store.root / ".upload-abcdefgh"
    upload_link.symlink_to(kept_path)

    recover(store)

    assert kept_path.read_bytes() == b"shared"
    assert orphan.is_file()
    assert missing_path.is_symlink()
    assert upload_link.is_symlink()
    assert [record.message for record in caplog.records] == [
        f"Missing blob {missing['sha256']} for artifact {missing['id']}"
    ]


def test_recovery_does_not_delete_case_variants(store, caplog):
    kept = artifact(store, "kept.txt", b"shared")
    path = store.blob_path(kept["sha256"])
    variant = path.rename(path.with_name(path.name.upper()))
    variant_shard = path.parent.rename(path.parent.with_name(path.parent.name.upper()))
    variant = variant_shard / variant.name
    expected = (
        []
        if path.is_file()
        else [f"Missing blob {kept['sha256']} for artifact {kept['id']}"]
    )

    recover(store)

    assert variant.read_bytes() == b"shared"
    assert [record.message for record in caplog.records] == expected


def test_recovery_reports_missing_page_asset_once(store, caplog):
    publisher = PagePublisher(store)
    data = b"<h1>shared</h1>"
    first = publisher.create_snapshot(html(data))
    second = publisher.create_snapshot(html(data))
    sha = sha256(data).hexdigest()
    store.blob_path(sha).unlink()

    recover(store)

    assert [record.message for record in caplog.records] == [
        f"Missing blob {sha} for page snapshot {min(first.id, second.id)}"
    ]


@pytest.mark.parametrize("fail_at", ["root", "shard"])
def test_recovery_mid_scan_failure_deletes_nothing(store, monkeypatch, fail_at):
    kept = artifact(store, "kept.txt", b"shared")
    kept_path = store.blob_path(kept["sha256"])
    shard = kept_path.parent
    orphan = shard / (shard.name + "0" * 62)
    orphan.write_bytes(b"orphan")
    upload = store.root / ".upload-abcdefgh"
    upload.write_bytes(b"partial")

    real_scandir = os.scandir

    class FailingScan:
        def __init__(self, entries, message):
            self._entries = entries
            self._message = message

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def __iter__(self):
            yield from self._entries
            if self._message is not None:
                raise OSError(self._message)

    def flaky_scandir(path):
        target = Path(path)
        if target == store.root:
            with real_scandir(path) as it:
                entries = sorted(
                    it, key=lambda entry: (entry.name != upload.name, entry.name)
                )
            return FailingScan(
                entries, "simulated root scan failure" if fail_at == "root" else None
            )
        if fail_at == "shard" and target == shard:
            with real_scandir(path) as it:
                entries = [entry for entry in it if entry.name == orphan.name]
            assert len(entries) == 1
            return FailingScan(entries, "simulated shard scan failure")
        return real_scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", flaky_scandir)
        with pytest.raises(OSError, match=f"simulated {fail_at} scan failure"):
            recover(store)

    assert orphan.read_bytes() == b"orphan"
    assert upload.read_bytes() == b"partial"
    assert kept_path.read_bytes() == b"shared"

    # Confirm both candidates are real deletions when the scan completes.
    recover(store)
    assert not orphan.exists()
    assert not upload.exists()
    assert kept_path.read_bytes() == b"shared"


def test_shared_bytes_survive_recovery_source_deletion_and_active_reader(store):
    publisher = PagePublisher(store)
    root = store.create_folder("root", None)["id"]
    child = store.create_folder("assets", root)["id"]
    index = artifact(store, "index.html", b"same", root)
    artifact(store, "app.mjs", b"export {}", child)
    first = publisher.create_snapshot(FolderSource(root))
    second = publisher.create_snapshot(ArtifactSource(index["id"]))
    store.purge(store.trash_folder(root)["id"])
    recover(store)
    assert read(publisher, first.token, "assets/app.mjs") == (
        "text/javascript",
        b"export {}",
    )
    assert publisher.delete_snapshot(first.id)
    with publisher.open_snapshot(second.token) as (_, path, _):
        assert publisher.delete_snapshot(second.id)
        assert read(publisher, second.token) is None
        recover(store)
        assert path.read_bytes() == b"same"
    assert not path.exists()


def test_artifact_delete_revokes_only_its_owned_preview(store):
    publisher = PagePublisher(store)
    source = artifact(store, "preview.html", b"shared")
    preview_token = store.db.execute(
        """SELECT s.token FROM artifact_previews p JOIN page_snapshots s ON p.snapshot_id = s.id
           WHERE p.artifact_id = ?""",
        (source["id"],),
    ).fetchone()[0]
    published = publisher.create_snapshot(ArtifactSource(source["id"]))
    assert store.trash_file(source["id"])
    assert read(publisher, preview_token) is None
    assert read(publisher, published.token) == ("text/html", b"shared")


def test_main_schema_upgrades_and_previous_release_runs_on_new_schema(tmp_path):
    with closing(sqlite3.connect(tmp_path / "artifacts.db")) as db:
        store = Storage(db, tmp_path / "blobs")
        publisher = PagePublisher(store)
        old = publisher.create(html(b"old"), "old page", None)
        # Leave exactly the page_snapshots table main created, then reopen.
        db.execute("DROP INDEX page_snapshots_page_version")
        for column in [*PAGE_METADATA_COLUMNS, *PAGE_VERSION_COLUMNS]:
            db.execute(f"ALTER TABLE page_snapshots DROP COLUMN {column}")
        for column in [*PAGE_STATE_COLUMNS, "last_version"]:
            db.execute(f"ALTER TABLE pages DROP COLUMN {column}")
        db.commit()
        publisher = PagePublisher(Storage(db, tmp_path / "blobs"))
        publisher.reconcile_versions()
        (version,) = publisher.versions(old["id"])
        assert dict(version) | {"created_at": None} == {
            "version": 1,
            "current": 1,
            "note": None,
            "published_by": None,
            "created_at": None,
            "size": 3,
            "file_count": 1,
            "title": "old page",
            "restored_from": None,
        }
        assert publisher.get(old["id"])["kind"] is None
        assert publisher.get(old["id"])["done_at"] is None
        assert publisher.get(old["id"])["series_slug"] is None
        page = publisher.create(
            bundle(
                ("index.html", b"new"),
                (
                    "page.json",
                    (
                        b'{"schema": 1, "kind": "report", "tags": ["a"],'
                        b' "series": {"slug": "la", "title": "LA", "position": 3}}'
                    ),
                ),
            ),
            None,
            None,
        )
        assert tuple(
            page[key]
            for key in (
                "title",
                "kind",
                "tags_json",
                "series_slug",
                "series_title",
                "series_position",
            )
        ) == ("site", "report", '["a"]', "la", "LA", 3)
        # The previous release's named-column write and read still work: the
        # series columns are nullable, so a snapshot without them stays valid.
        db.execute(
            """INSERT INTO page_snapshots (id, token, created_at, kind, tags_json)
               VALUES ('s', 't', 'now', 'report', '[]')"""
        )
        db.execute(
            """INSERT INTO pages (id, title, current_snapshot_id, created_at, updated_at)
               VALUES ('p', 'previous', 's', 'now', 'now')"""
        )
        rows = db.execute(
            """SELECT p.id, p.title, p.created_at, p.updated_at,
                      SUM(a.size) AS size, COUNT(*) AS file_count
               FROM pages p JOIN page_assets a ON a.snapshot_id = p.current_snapshot_id
               GROUP BY p.id ORDER BY p.id"""
        ).fetchall()
        assert sorted(row["title"] for row in rows) == ["old page", "site"]
        # The reading-state release names its state columns too, so it ignores progress_json.
        db.commit()
        publisher.set_state(old["id"], {"progress_json": '{"media":{},"section":"a"}'})
        db.execute("UPDATE pages SET done_at = 'now' WHERE id = ?", (old["id"],))
        row = db.execute(
            "SELECT p.id, p.last_opened_at, p.done_at FROM pages p WHERE p.id = ?",
            (old["id"],),
        ).fetchone()
        assert tuple(row) == (old["id"], None, "now")
        assert publisher.get(old["id"])["progress_json"] == '{"media":{},"section":"a"}'


def test_create_normalizes_explicit_and_fallback_titles_atomically(store):
    publisher = PagePublisher(store)
    trimmed = publisher.create(html(b"<p>one</p>"), "  Trimmed  ", None)
    assert trimmed["title"] == "Trimmed"

    long_fallback = publisher.create(
        UploadSource("x" * 240 + ".html", BytesIO(b"<p>two</p>")), None, None
    )
    assert long_fallback["title"] == "x" * 200

    for bad_title in ("", "   ", "y" * 201, "bad\x00title", "bad\u200btitle"):
        with pytest.raises(InvalidBundle, match="title:"):
            publisher.create(html(b"<p>bad</p>"), bad_title, None)

    events = store.db.execute(
        "SELECT kind, object_id, event_title FROM activity_events ORDER BY id"
    ).fetchall()
    assert [tuple(row) for row in events] == [
        ("page_published", trimmed["id"], "published Trimmed"),
        ("page_published", long_fallback["id"], f"published {'x' * 200}"),
    ]
