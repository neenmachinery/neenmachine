"""NM-309 library listing, native Jellyfin links, and the offline upload restore step."""

from __future__ import annotations

import io
import os
import shutil
import sqlite3
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from media_upload_env import Env, make_env
from nm_svc_media import links, storage, uploads
from nm_svc_media.app import create_app
from nm_svc_media.jellyfin import (
    JellyfinClient,
    JellyfinMovieItem,
    JellyfinMoviePage,
    JellyfinProbeResult,
    parse_movie_page,
)
from nm_svc_media.model import CandidateFileInput
from nm_svc_media.mount import MountCheckResult
from nm_svc_media.restore_cli import HELD_DIR, run_cli

ID_A = "a" * 32
ID_B = "b" * 32


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return make_env(tmp_path)


def _imported(env: Env, title: str, *, seen: str) -> tuple[str, str]:
    """Insert a settled imported candidate + import; returns (candidate_id, import_id)."""
    rel = f"Movies/{title} (2001)/{title} (2001).mkv"
    cand = storage.create_observed_candidate(
        source_relpath=f"incoming/{title}.mkv",
        files=[
            CandidateFileInput(
                kind="video",
                current_relpath=rel,
                source_dev=1,
                source_ino=abs(hash(title)) % 10**9,
                size=1,
                mtime_ns=1,
            )
        ],
        state="imported",
        location="movies",
        now=seen,
        database=env.db,
    )
    import_id = storage.new_id()
    with storage._tx(env.db, write=True) as db:
        db.execute(
            "INSERT INTO imports (id, candidate_id, target_relpath, title, year,"
            " imported_at) VALUES (?, ?, ?, ?, 2001, ?)",
            (import_id, cand.id, f"Movies/{title} (2001)", title, seen),
        )
    return cand.id, import_id


class _Library(JellyfinClient):
    """Fake native library: stable slices of `items`; `hooks[start]` can replace a page."""

    def __init__(self, items: list[JellyfinMovieItem]) -> None:
        super().__init__()
        self.items = list(items)
        self.hooks: dict[int, object] = {}
        self.starts: list[int] = []
        self.id_reads: list[tuple[str, ...]] = []

    def movie_page(self, config, *, start_index, limit=200):
        self.starts.append(start_index)
        hook = self.hooks.pop(start_index, None)
        if hook is not None:
            page = hook()
            if page is not None:
                return page
        chunk = tuple(self.items[start_index : start_index + limit])
        return JellyfinMoviePage(
            ok=True, items=chunk, total=len(self.items), raw_count=len(chunk)
        )

    def movies_by_id(self, config, item_ids):
        self.id_reads.append(item_ids)
        hit = tuple(i for i in self.items if i.item_id in item_ids)
        return JellyfinMoviePage(ok=True, items=hit, total=len(hit), raw_count=len(hit))


def _scanner(page_size: int = 100, pages: int = 2) -> links.LinkScanner:
    return links.LinkScanner(page_size=page_size, pages_per_tick=pages, tick_budget=1e9)


def _other(n: int) -> JellyfinMovieItem:
    return JellyfinMovieItem(f"{n:032x}", f"/x/{n}.mkv")


def _path(env: Env, title: str) -> str:
    return f"{env.root}/Movies/{title} (2001)/{title} (2001).mkv"


# --- Jellyfin reply parsing ------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"Items": {}, "TotalRecordCount": 1},
        {"Items": []},
        {"Items": [], "TotalRecordCount": -1},
        {"Items": [], "TotalRecordCount": True},
    ],
)
def test_movie_page_envelope_fails_closed(payload):
    assert not parse_movie_page(payload, limit=10).ok


def test_movie_page_skips_pathless_items_and_fails_closed_on_bad_ids():
    page = parse_movie_page(
        {
            "TotalRecordCount": 5,
            "Items": [
                {"Id": ID_A, "Path": "/v/a.mkv"},
                {"Id": ID_B, "Path": "relative.mkv"},
                {"Id": ID_B, "Path": "/v/\x00.mkv"},
                {"Id": ID_B},
            ],
        },
        limit=10,
    )
    assert page.ok and page.items == (JellyfinMovieItem(ID_A, "/v/a.mkv"),)
    assert page.raw_count == 4
    for bad in ({"Id": "x", "Path": "/v/c.mkv"}, {"Id": ID_A.upper()}, "junk"):
        assert not parse_movie_page(
            {"TotalRecordCount": 1, "Items": [bad]}, limit=10
        ).ok
    assert not parse_movie_page({"TotalRecordCount": 2, "Items": [{}, {}]}, limit=1).ok


def test_item_url_uses_web_route_and_escapes():
    assert (
        links.item_url("http://jellyfin:8096", ID_A)
        == f"http://jellyfin:8096/web/#/details?id={ID_A}"
    )
    assert links.item_url("http://jellyfin:8096/web/index.html", ID_A).endswith(
        f"/web/#/details?id={ID_A}"
    )
    assert links.item_url(None, ID_A) is None


# --- link lookup -------------------------------------------------------------------


def _link(env: Env, import_id: str):
    with storage._tx(env.db) as db:
        return db.execute(
            "SELECT * FROM media_links WHERE import_id = ?", (import_id,)
        ).fetchone()


def _cache_link(env: Env, imp: str, item: str) -> None:
    with storage._tx(env.db, write=True) as db:
        links._seed_rows(db, "2000-01-01T00:00:00.000000Z")
        db.execute(
            "UPDATE media_links SET item_id = ? WHERE import_id = ?", (item, imp)
        )


def test_exact_unique_path_links_and_same_titles_stay_distinct(env):
    _c1, i1 = _imported(env, "Twin", seen="2026-01-01T00:00:00.000000Z")
    _c2, i2 = _imported(env, "Twin 2", seen="2026-01-02T00:00:00.000000Z")
    lib = _Library(
        [
            JellyfinMovieItem(ID_A, _path(env, "Twin")),
            JellyfinMovieItem(ID_B, _path(env, "Twin 2")),
            JellyfinMovieItem("c" * 32, f"{env.root}/Movies/Twin (2001)/other.mkv"),
        ]
    )
    scanner = _scanner()
    summary = links.refresh_links(env.cfg, lib, database=env.db, scanner=scanner)
    assert summary.complete and summary.linked == 2 and lib.starts == [0]
    assert lib.id_reads == [(ID_A, ID_B)]
    assert _link(env, i1)["item_id"] == ID_A and _link(env, i2)["item_id"] == ID_B
    # Fresh links are not rechecked: no network until due.
    assert (
        links.refresh_links(env.cfg, lib, database=env.db, scanner=scanner).checked == 0
    )
    assert lib.starts == [0]


def test_duplicate_path_or_absent_gives_no_link_and_backs_off(env):
    _c, imp = _imported(env, "Dup", seen="2026-01-01T00:00:00.000000Z")
    _c2, absent = _imported(env, "Gone", seen="2026-01-01T00:00:00.000000Z")
    lib = _Library(
        [
            JellyfinMovieItem(ID_A, _path(env, "Dup")),
            JellyfinMovieItem(ID_B, _path(env, "Dup")),
        ]
    )
    now = datetime(2026, 2, 1, tzinfo=UTC)
    links.refresh_links(env.cfg, lib, database=env.db, now=now, scanner=_scanner())
    for i in (imp, absent):
        row = _link(env, i)
        assert row["item_id"] is None and row["attempts"] == 1
        assert row["next_check_at"] > links._iso(now)


def test_library_spanning_several_ticks_resumes_and_publishes_once_complete(env):
    _c, imp = _imported(env, "Late", seen="2026-01-01T00:00:00.000000Z")
    _c2, kept = _imported(env, "Kept", seen="2026-01-01T00:00:00.000000Z")
    _cache_link(env, kept, ID_B)
    lib = _Library(
        [_other(n) for n in range(4)] + [JellyfinMovieItem(ID_A, _path(env, "Late"))]
    )
    scanner = _scanner(page_size=2, pages=1)
    for expected_start in (0, 2):
        summary = links.refresh_links(env.cfg, lib, database=env.db, scanner=scanner)
        assert not summary.complete and summary.pages == 1
        assert lib.starts[-1] == expected_start
        # Nothing is published or cleared from an incomplete sweep.
        assert _link(env, imp)["item_id"] is None
        assert _link(env, kept)["item_id"] == ID_B
    summary = links.refresh_links(env.cfg, lib, database=env.db, scanner=scanner)
    assert summary.complete and lib.starts == [0, 2, 4]
    assert _link(env, imp)["item_id"] == ID_A
    assert _link(env, kept)["item_id"] is None  # the verified sweep says it is gone


@pytest.mark.parametrize("fault", ["short", "empty", "total_changed", "repeat"])
def test_unproven_page_sequence_discards_the_sweep(env, fault):
    _c, imp = _imported(env, "Kept", seen="2026-01-01T00:00:00.000000Z")
    _cache_link(env, imp, ID_A)
    items = [_other(n) for n in range(5)] + [
        JellyfinMovieItem(ID_A, _path(env, "Kept"))
    ]
    lib = _Library(items)
    middle = {
        # A short middle page with a correct total would silently skip records.
        "short": JellyfinMoviePage(ok=True, items=(items[2],), total=6, raw_count=1),
        "empty": JellyfinMoviePage(ok=True, items=(), total=6, raw_count=0),
        "total_changed": JellyfinMoviePage(
            ok=True, items=tuple(items[2:4]), total=7, raw_count=2
        ),
        "repeat": JellyfinMoviePage(
            ok=True, items=(items[1], items[2]), total=6, raw_count=2
        ),
    }[fault]
    lib.hooks[2] = lambda: middle
    scanner = _scanner(page_size=2, pages=5)
    summary = links.refresh_links(env.cfg, lib, database=env.db, scanner=scanner)
    assert not summary.complete
    assert summary.failed_reason in ("page_coverage", "index_changed")
    assert lib.id_reads == []
    row = _link(env, imp)
    assert row["item_id"] == ID_A and row["attempts"] == 0
    # The next tick starts a fresh sweep from the first page and completes.
    summary = links.refresh_links(env.cfg, lib, database=env.db, scanner=scanner)
    assert summary.complete and lib.starts[-3:] == [0, 2, 4]
    assert _link(env, imp)["item_id"] == ID_A


def test_transient_failure_keeps_read_pages_and_retries_later(env):
    _c, imp = _imported(env, "Late", seen="2026-01-01T00:00:00.000000Z")
    lib = _Library(
        [_other(n) for n in range(2)] + [JellyfinMovieItem(ID_A, _path(env, "Late"))]
    )
    clock = [0.0]
    scanner = links.LinkScanner(
        page_size=2, pages_per_tick=5, tick_budget=1e9, clock=lambda: clock[0]
    )
    lib.hooks[2] = lambda: JellyfinMoviePage(ok=False, reason="jellyfin_timeout")
    summary = links.refresh_links(env.cfg, lib, database=env.db, scanner=scanner)
    assert summary.failed_reason == "jellyfin_timeout" and lib.starts == [0, 2]
    assert (
        links.refresh_links(
            env.cfg, lib, database=env.db, scanner=scanner
        ).failed_reason
        == "retry_wait"
    )
    clock[0] += links.MAX_FETCH_RETRY_SECONDS
    summary = links.refresh_links(env.cfg, lib, database=env.db, scanner=scanner)
    assert summary.complete and lib.starts == [0, 2, 2]
    assert _link(env, imp)["item_id"] == ID_A


def test_hit_whose_id_now_has_another_path_is_not_linked(env):
    _c, imp = _imported(env, "Swap", seen="2026-01-01T00:00:00.000000Z")
    lib = _Library([JellyfinMovieItem(ID_A, _path(env, "Swap"))])

    class _Moved(_Library):
        def movies_by_id(self, config, item_ids):
            return JellyfinMoviePage(
                ok=True,
                items=(JellyfinMovieItem(ID_A, "/x/moved.mkv"),),
                total=1,
                raw_count=1,
            )

    moved = _Moved(lib.items)
    links.refresh_links(env.cfg, moved, database=env.db, scanner=_scanner())
    assert _link(env, imp)["item_id"] is None


def test_stale_result_discarded_when_import_path_changes_during_lookup(env):
    cand, imp = _imported(env, "Moved", seen="2026-01-01T00:00:00.000000Z")
    lib = _Library([JellyfinMovieItem(ID_A, _path(env, "Moved"))])

    def move():
        with storage._tx(env.db, write=True) as db:
            db.execute(
                "UPDATE candidate_files SET current_relpath = ? WHERE candidate_id = ?",
                ("Movies/Elsewhere (2001)/Moved (2001).mkv", cand),
            )

    lib.hooks[0] = move  # moved on disk; the cache row is not reseeded yet
    links.refresh_links(env.cfg, lib, database=env.db, scanner=_scanner())
    row = _link(env, imp)
    assert row["item_id"] is None and row["attempts"] == 0
    links.refresh_links(env.cfg, lib, database=env.db, scanner=_scanner())
    assert _link(env, imp)["video_relpath"].startswith("Movies/Elsewhere")


# --- library ---------------------------------------------------------------------


def _app(env: Env):
    return create_app(
        config_loader=lambda: env.cfg,
        mount_checker=lambda _c: MountCheckResult(ok=True, layout_verified=True),
        jellyfin_prober=lambda _c: JellyfinProbeResult(state="reachable"),
        database=env.db,
        enable_scheduler=False,
        mount_guard_factory=env.guard,
        reconcile_lock=threading.Lock(),
        upload_owner=threading.Lock(),
    )


def test_library_sections_keyset_paging_and_links(env):
    ids = []
    for n in range(3):
        cid, imp = _imported(env, f"Film{n}", seen=f"2026-01-0{n + 1}T00:00:00.000000Z")
        ids.append(cid)
    with storage._tx(env.db, write=True) as db:
        links._seed_rows(db, "2000-01-01T00:00:00.000000Z")
        db.execute(
            "UPDATE media_links SET item_id = ? WHERE import_id = ?", (ID_A, imp)
        )
    review = storage.create_observed_candidate(
        source_relpath="review/x/Clip.mkv",
        files=[
            CandidateFileInput(
                kind="video",
                current_relpath="incoming/Clip.mkv",
                source_dev=1,
                source_ino=99,
                size=1,
                mtime_ns=1,
            )
        ],
        state="review",
        location="incoming",
        review_reason="year_missing",
        database=env.db,
    )
    with TestClient(_app(env)) as c:
        page = c.get("/media/api/library", params={"limit": 2}).json()
        assert [r["id"] for r in page["library"]["items"]] == [ids[2], ids[1]]
        assert page["library"]["items"][0]["link_state"] == "ready"
        assert page["library"]["items"][0]["jellyfin_url"].endswith(
            f"#/details?id={ID_A}"
        )
        assert page["library"]["items"][1]["link_state"] == "pending"
        assert page["review"]["items"][0]["id"] == review.id
        assert page["review"]["items"][0]["state"] == "review"
        assert page["review"]["items"][0]["issue"] == "year_missing"
        assert page["review"]["next_after"] is None
        nxt = c.get(
            "/media/api/library",
            params={"limit": 2, "library_after": page["library"]["next_after"]},
        ).json()
        assert [r["id"] for r in nxt["library"]["items"]] == [ids[0]]
        assert nxt["library"]["next_after"] is None
        for bad in ("../x", "!!", "YWJj"):
            assert (
                c.get("/media/api/library", params={"library_after": bad}).status_code
                == 400
            )
        assert c.get("/media/api/library", params={"limit": 101}).status_code == 400


# --- offline restore inventory -----------------------------------------------------


def _pending_handoff(env: Env) -> tuple[str, str]:
    """Upload fully received with its intent committed and the file renamed to incoming/."""
    owner, recon = threading.Lock(), threading.Lock()
    u = uploads.UploadAuthority(
        config_loader=lambda: env.cfg,
        mount_guard_factory=env.guard,
        database=env.db,
        owner=owner,
        reconcile=recon,
    )
    view, _ = u.mutate("create", str(uuid.uuid4()), name="Late (2024).mkv", size=3)
    w = u.mutate("chunk", view.id, offset=0, length=3)
    w.write(b"abc")
    w.commit()
    w.close(committed=True)
    u.mutate("seal", view.id)
    os.rename(env.private / f"{view.id}.part", env.incoming / "Late (2024).mkv")
    return view.id, "Late (2024).mkv"


def _restore(env: Env, *args: str) -> tuple[int, str]:
    out = io.StringIO()
    code = run_cli(
        list(args), config_loader=lambda: env.cfg, guard_factory=env.guard, stdout=out
    )
    return code, out.getvalue()


def test_restore_moves_pending_handoff_missing_from_backup_out_of_intake(env, tmp_path):
    snapshot = tmp_path / "snapshot.db"
    shutil.copy2(env.db, snapshot)  # backup taken before the upload started
    _uid, leaf = _pending_handoff(env)
    (env.incoming / "Dropped (1999).mkv").write_bytes(b"drop")
    code, out = _restore(env, "--working", str(snapshot), "--current", str(env.db))
    assert code == 1 and "pending upload handoffs in intake: 1" in out
    assert (env.incoming / leaf).exists()  # dry run changes nothing
    code, _ = _restore(
        env, "--working", str(snapshot), "--current", str(env.db), "--apply"
    )
    assert code == 0
    assert not (env.incoming / leaf).exists()
    assert (env.private / HELD_DIR / leaf).read_bytes() == b"abc"
    assert (env.incoming / "Dropped (1999).mkv").exists()
    with sqlite3.connect(snapshot) as db:
        assert db.execute("SELECT count(*) FROM web_uploads").fetchone()[0] == 0


def test_restore_with_unreadable_current_db_keeps_media_stopped(env, tmp_path):
    snapshot = tmp_path / "snapshot.db"
    shutil.copy2(env.db, snapshot)
    _uid, leaf = _pending_handoff(env)
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"not a database" * 100)
    code, out = _restore(
        env, "--working", str(snapshot), "--current", str(broken), "--apply"
    )
    assert code == 2 and "keep media stopped" in out
    assert (env.incoming / leaf).exists()
    code, _ = _restore(
        env,
        "--working",
        str(snapshot),
        "--current",
        str(broken),
        "--apply",
        "--quarantine-unresolved",
    )
    assert code == 0 and (env.private / HELD_DIR / leaf).read_bytes() == b"abc"


def test_restore_strips_journal_rows_present_in_backup(env, tmp_path):
    _uid, leaf = _pending_handoff(env)
    snapshot = tmp_path / "snapshot.db"
    with sqlite3.connect(env.db) as src, sqlite3.connect(snapshot) as dst:
        src.backup(dst)
    code, _ = _restore(env, "--working", str(snapshot), "--apply")
    assert code == 0 and (env.private / HELD_DIR / leaf).exists()
    with sqlite3.connect(snapshot) as db:
        assert db.execute("SELECT count(*) FROM web_uploads").fetchone()[0] == 0


def _unrelated_db(path: Path) -> Path:
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
    return path


def test_restore_treats_an_unrelated_current_db_as_unreadable(env, tmp_path):
    snapshot = tmp_path / "snapshot.db"
    shutil.copy2(env.db, snapshot)
    _uid, leaf = _pending_handoff(env)
    for current in (_unrelated_db(tmp_path / "other.db"), tmp_path / "empty.db"):
        sqlite3.connect(current).close()
        code, out = _restore(
            env, "--working", str(snapshot), "--current", str(current), "--apply"
        )
        assert code == 2 and "current journal: unreadable" in out
        assert (env.incoming / leaf).exists()


def test_restore_accepts_a_verified_pre_upload_media_db(env, tmp_path):
    snapshot = tmp_path / "snapshot.db"
    shutil.copy2(env.db, snapshot)
    old = tmp_path / "old.db"
    shutil.copy2(env.db, old)
    with sqlite3.connect(old) as db:
        db.execute("DROP TABLE media_links")
        db.execute("DROP TABLE web_uploads")
    (env.incoming / "Dropped (1999).mkv").write_bytes(b"drop")
    code, out = _restore(env, "--working", str(snapshot), "--current", str(old))
    assert code == 0 and "current journal: readable" in out


@pytest.mark.parametrize("kind", ["foreign_key", "unrelated", "corrupt"])
def test_restore_validates_the_working_copy_before_any_move(env, tmp_path, kind):
    _uid, leaf = _pending_handoff(env)
    working = tmp_path / "working.db"
    if kind == "foreign_key":
        shutil.copy2(env.db, working)
        with sqlite3.connect(working) as db:
            db.execute(
                "INSERT INTO imports (id, candidate_id, target_relpath, title, year,"
                " imported_at) VALUES (?, ?, 'Movies/X (2001)', 'X', 2001, ?)",
                ("e" * 32, "f" * 32, "2026-01-01T00:00:00.000000Z"),
            )
    elif kind == "unrelated":
        _unrelated_db(working)
    else:
        working.write_bytes(b"SQLite format 3\x00" + b"\x00" * 4000)
    code, out = _restore(
        env,
        "--working",
        str(working),
        "--current",
        str(env.db),
        "--apply",
        "--quarantine-unresolved",
    )
    assert (env.incoming / leaf).exists(), "intake moved before validation"
    assert not (env.private / HELD_DIR).exists()
    assert code == 3 and out.startswith("error: working copy")
