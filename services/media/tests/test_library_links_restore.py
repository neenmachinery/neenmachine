"""NM-309 library listing, native Jellyfin links, and the offline upload restore step."""

from __future__ import annotations

import io
import os
import shutil
import sqlite3
import threading
import uuid
from datetime import UTC, datetime, timedelta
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
    """Fake native library: `find_movies` returns items whose path holds the term."""

    def __init__(self, items: list[JellyfinMovieItem]) -> None:
        super().__init__()
        self.items = list(items)
        self.terms: list[str] = []
        self.hook = None
        self.down = False

    def find_movies(self, config, *, search_term, limit):
        self.terms.append(search_term)
        if self.hook is not None:
            self.hook()
        if self.down:
            return JellyfinMoviePage(ok=False, reason="jellyfin_unreachable")
        hits = [i for i in self.items if search_term.lower() in i.path.lower()]
        return JellyfinMoviePage(
            ok=True,
            items=tuple(hits[:limit]),
            total=len(hits),
            raw_count=len(hits[:limit]),
        )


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
    summary = links.refresh_links(env.cfg, lib, database=env.db)
    assert summary.linked == 2 and sorted(lib.terms) == ["Twin", "Twin 2"]
    assert _link(env, i1)["item_id"] == ID_A and _link(env, i2)["item_id"] == ID_B
    # Fresh links are not rechecked: no network until due.
    assert links.refresh_links(env.cfg, lib, database=env.db).checked == 0
    assert sorted(lib.terms) == ["Twin", "Twin 2"]


@pytest.mark.parametrize(
    "case", ["two_exact", "same_id_twice", "no_match", "search_miss", "truncated"]
)
def test_no_unique_exact_path_gives_no_link_and_backs_off(env, case):
    _c, imp = _imported(env, "Dup", seen="2026-01-01T00:00:00.000000Z")
    _cache_link(env, imp, ID_A)  # an earlier link must not survive a conclusive miss
    exact = _path(env, "Dup")
    items = {
        "two_exact": [JellyfinMovieItem(ID_A, exact), JellyfinMovieItem(ID_B, exact)],
        # One item returned twice: a malformed reply, not "exactly one".
        "same_id_twice": [
            JellyfinMovieItem(ID_B, exact),
            JellyfinMovieItem(ID_B, exact),
        ],
        "no_match": [JellyfinMovieItem(ID_A, f"{env.root}/Movies/Dup (2001)/x.mkv")],
        # The title search does not find the item at all (renamed metadata).
        "search_miss": [JellyfinMovieItem(ID_A, "/other/Elsewhere.mkv")],
        "truncated": [
            JellyfinMovieItem(f"{n:032x}", f"/x/Dup{n}.mkv") for n in range(30)
        ]
        + [JellyfinMovieItem(ID_A, exact)],
    }[case]
    lib = _Library(items)
    now = datetime(2026, 2, 1, tzinfo=UTC)
    summary = links.refresh_links(env.cfg, lib, database=env.db, now=now)
    assert summary.linked == 0 and summary.checked == 1
    row = _link(env, imp)
    assert row["item_id"] is None and row["attempts"] == 1
    assert row["next_check_at"] > links._iso(now)


def test_transient_failure_keeps_the_cached_link_and_backs_off(env):
    _c, imp = _imported(env, "Kept", seen="2026-01-01T00:00:00.000000Z")
    _cache_link(env, imp, ID_A)
    lib = _Library([])
    lib.down = True
    now = datetime(2026, 2, 1, tzinfo=UTC)
    summary = links.refresh_links(env.cfg, lib, database=env.db, now=now)
    assert summary.failed_reason == "jellyfin_unreachable"
    row = _link(env, imp)
    assert row["item_id"] == ID_A and row["attempts"] == 1
    assert row["next_check_at"] > links._iso(now)


def test_lookups_per_tick_and_time_budget_are_bounded(env):
    for n in range(links.LOOKUPS_PER_TICK + 3):
        _imported(env, f"Film{n}", seen=f"2026-01-0{n + 1}T00:00:00.000000Z")
    lib = _Library([])
    summary = links.refresh_links(env.cfg, lib, database=env.db)
    assert summary.checked == links.LOOKUPS_PER_TICK == len(lib.terms)
    # The time budget ends a tick early: one lookup, then the clock has run out.
    ticks = iter([0.0, 0.0, links.TICK_BUDGET_SECONDS, links.TICK_BUDGET_SECONDS])
    summary = links.refresh_links(
        env.cfg, lib, database=env.db, clock=lambda: next(ticks)
    )
    assert summary.checked == 1


def test_stale_result_discarded_when_import_path_changes_during_lookup(env):
    cand, imp = _imported(env, "Moved", seen="2026-01-01T00:00:00.000000Z")
    lib = _Library([JellyfinMovieItem(ID_A, _path(env, "Moved"))])

    def move():
        lib.hook = None
        with storage._tx(env.db, write=True) as db:
            db.execute(
                "UPDATE candidate_files SET current_relpath = ? WHERE candidate_id = ?",
                ("Movies/Elsewhere (2001)/Moved (2001).mkv", cand),
            )

    lib.hook = move  # moved on disk; the cache row is not reseeded yet
    links.refresh_links(env.cfg, lib, database=env.db)
    row = _link(env, imp)
    assert row["item_id"] is None and row["attempts"] == 0
    links.refresh_links(env.cfg, lib, database=env.db)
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


def test_restore_inventories_tombstones_like_holds_and_keeps_them(env, tmp_path):
    snapshot = tmp_path / "snapshot.db"
    shutil.copy2(env.db, snapshot)  # backup taken before the abort
    partial = env.incoming / "Partial (2020).mkv"
    partial.write_bytes(b"abc")
    st = partial.stat()
    with sqlite3.connect(env.db) as db:
        db.execute(
            "INSERT INTO upload_tombstones (volume_dev, ino, size, mtime_ns,"
            " parent_ino, slot, created_at) VALUES (?, ?, ?, ?, 1, 'x.part', 't')",
            (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns),
        )
    code, out = _restore(env, "--working", str(snapshot), "--current", str(env.db))
    assert code == 1 and "pending upload handoffs in intake: 1" in out
    code, _ = _restore(
        env, "--working", str(snapshot), "--current", str(env.db), "--apply"
    )
    assert code == 0
    assert (env.private / HELD_DIR / partial.name).read_bytes() == b"abc"
    with sqlite3.connect(snapshot) as db:
        kept = db.execute("SELECT volume_dev, ino FROM upload_tombstones").fetchall()
    assert kept == [(st.st_dev, st.st_ino)]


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


def test_find_movies_sends_one_bounded_targeted_items_query(env, monkeypatch):
    seen = []
    monkeypatch.setattr(
        JellyfinClient,
        "_items_query",
        lambda self, config, query, *, limit: (
            seen.append((query, limit)) or JellyfinMoviePage(ok=True, total=0)
        ),
    )
    JellyfinClient().find_movies(env.cfg, search_term="Amélie & Co/1", limit=20)
    ((query, limit),) = seen
    assert limit == 20
    assert query.startswith("/Items?Recursive=true&IncludeItemTypes=Movie&Fields=Path")
    assert "&searchTerm=Am%C3%A9lie%20%26%20Co%2F1&Limit=20" in query


# --- holds survive a DB-only restore wherever the file sits --------------------------


def _restore_into_live(env: Env, working: Path) -> None:
    with sqlite3.connect(working) as src, sqlite3.connect(env.db) as dst:
        src.backup(dst)


def _partial_in_review(env: Env) -> Path:
    """A 3-of-6 byte upload whose stage file was moved into public review/."""
    from test_upload_authority_table import Rig, _slot

    rig = Rig(env)
    try:
        uid = rig.create(size=6).json()["id"]
        assert rig.patch(uid, 0, b"abc").status_code == 200
        moved = env.root / "review" / "Moved (2020).mkv"
        _slot(env, uid).rename(moved)
    finally:
        rig.close()
    return moved


def _handoff_moved_out(env: Env) -> Path:
    """A complete-size journaled handoff moved out of incoming/ before the restore."""
    _uid, leaf = _pending_handoff(env)
    moved = env.root / "review" / leaf
    (env.incoming / leaf).rename(moved)
    return moved


@pytest.mark.parametrize("where", ["partial_in_review", "handoff_moved_out"])
def test_restore_keeps_a_hold_whose_file_is_outside_intake(env, tmp_path, where):
    from test_upload_authority_table import Rig, _cands

    snapshot = tmp_path / "snapshot.db"
    shutil.copy2(env.db, snapshot)  # the backup predates the upload
    moved = (
        _partial_in_review(env)
        if where == "partial_in_review"
        else _handoff_moved_out(env)
    )
    code, _ = _restore(
        env, "--working", str(snapshot), "--current", str(env.db), "--apply"
    )
    assert code == 0
    _restore_into_live(env, snapshot)
    moved.rename(env.incoming / moved.name)  # the operator drags it back
    rig = Rig(env)
    try:
        t0 = datetime.now(UTC)
        rig.reconcile(t0)
        rig.reconcile(t0 + timedelta(seconds=120))
        assert _cands(env) == [], "a restore dropped the hold of an upload"
    finally:
        rig.close()
    assert (env.incoming / moved.name).exists()


# --- offline settle before a downgrade or a drive move ------------------------------

SETTLE_HELD = Path(".staging") / ".web-uploads" / "settle-held"


def _tombstone(env: Env, path: Path) -> None:
    st = path.stat()
    with sqlite3.connect(env.db) as db:
        db.execute(
            "INSERT INTO upload_tombstones (volume_dev, ino, size, mtime_ns,"
            " parent_ino, slot, created_at) VALUES (?, ?, ?, ?, 1, 'x.part', 't')",
            (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns),
        )


def _settle_found_partial(env: Env, tmp_path: Path) -> Path:
    partial = env.incoming / "Partial (2020).mkv"
    partial.write_bytes(b"abc")
    _tombstone(env, partial)
    return partial


def _settle_found_handoff(env: Env, tmp_path: Path) -> Path:
    snapshot = tmp_path / "snapshot.db"
    shutil.copy2(env.db, snapshot)
    moved = _handoff_moved_out(env)
    code, _ = _restore(
        env, "--working", str(snapshot), "--current", str(env.db), "--apply"
    )
    assert code == 0
    _restore_into_live(env, snapshot)
    folder = env.root / "Movies" / "Late (2024)"
    folder.mkdir()
    return moved.rename(folder / moved.name)


def _settle_missing(env: Env, tmp_path: Path) -> None:
    gone = env.incoming / "Gone (2001).mkv"
    gone.write_bytes(b"abc")
    _tombstone(env, gone)
    (tmp_path / "elsewhere").mkdir()
    gone.rename(tmp_path / "elsewhere" / gone.name)  # off the media volume tree


def _settle_pending(env: Env, tmp_path: Path) -> None:
    from test_upload_authority_table import Rig

    rig = Rig(env)
    try:
        uid = rig.create(size=6).json()["id"]
        assert rig.patch(uid, 0, b"abc").status_code == 200
    finally:
        rig.close()


@pytest.mark.parametrize(
    ("row", "code", "line"),
    [
        ("found_partial", 0, "moved to quarantine: 1"),
        ("found_handoff", 0, "moved to quarantine: 1"),
        ("missing", 1, "unresolved holds: 1"),
        ("pending", 1, "pending uploads: 1"),
    ],
)
def test_settle_quarantines_every_found_hold_and_fails_while_any_remains(
    env, tmp_path, row, code, line
):
    unrelated = [env.incoming / "Drop (1999).mkv", env.root / "review" / "Other.mkv"]
    for f in unrelated:
        f.write_bytes(b"mine")
    build = {
        "found_partial": _settle_found_partial,
        "found_handoff": _settle_found_handoff,
        "missing": _settle_missing,
        "pending": _settle_pending,
    }[row]
    found = build(env, tmp_path)
    data = None if found is None else found.read_bytes()
    got, out = _restore(env, "settle", "--db", str(env.db))
    assert (got, line in out) == (code, True), out
    if found is not None:
        assert not found.exists()
        assert (env.root / SETTLE_HELD / found.name).read_bytes() == data
        assert f"moved: {found.name}" in out
    for f in unrelated:
        assert f.read_bytes() == b"mine", "settle touched an unrelated file"
    with sqlite3.connect(env.db) as db:
        tombs = db.execute("SELECT count(*) FROM upload_tombstones").fetchone()[0]
    assert tombs == (0 if row == "pending" else 1), "settle dropped a hold"
