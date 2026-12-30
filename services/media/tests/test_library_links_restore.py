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


class _Pages(JellyfinClient):
    def __init__(self, pages: list[JellyfinMoviePage]) -> None:
        super().__init__()
        self.pages = pages
        self.calls = 0

    def movie_page(self, config, *, start_index, limit=200):
        page = self.pages[min(self.calls, len(self.pages) - 1)]
        self.calls += 1
        return page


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


def test_movie_page_skips_invalid_items_and_bounds_size():
    page = parse_movie_page(
        {
            "TotalRecordCount": 5,
            "Items": [
                {"Id": ID_A, "Path": "/v/a.mkv"},
                {"Id": ID_A.upper(), "Path": "/v/b.mkv"},
                {"Id": "x", "Path": "/v/c.mkv"},
                {"Id": ID_B, "Path": "relative.mkv"},
                {"Id": ID_B, "Path": "/v/\x00.mkv"},
                "junk",
            ],
        },
        limit=10,
    )
    assert page.ok and page.items == (JellyfinMovieItem(ID_A, "/v/a.mkv"),)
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


def test_exact_unique_path_links_and_same_titles_stay_distinct(env):
    _c1, i1 = _imported(env, "Twin", seen="2026-01-01T00:00:00.000000Z")
    _c2, i2 = _imported(env, "Twin 2", seen="2026-01-02T00:00:00.000000Z")
    client = _Pages(
        [
            JellyfinMoviePage(
                ok=True,
                total=3,
                items=(
                    JellyfinMovieItem(ID_A, _path(env, "Twin")),
                    JellyfinMovieItem(ID_B, _path(env, "Twin 2")),
                    JellyfinMovieItem(
                        "c" * 32, f"{env.root}/Movies/Twin (2001)/other.mkv"
                    ),
                ),
            )
        ]
    )
    summary = links.refresh_links(env.cfg, client, database=env.db)
    assert summary.linked == 2 and client.calls == 1
    assert _link(env, i1)["item_id"] == ID_A and _link(env, i2)["item_id"] == ID_B
    # Fresh links are not rechecked: no network until due.
    assert links.refresh_links(env.cfg, client, database=env.db).checked == 0
    assert client.calls == 1


def test_duplicate_path_or_absent_gives_no_link_and_backs_off(env):
    _c, imp = _imported(env, "Dup", seen="2026-01-01T00:00:00.000000Z")
    client = _Pages(
        [
            JellyfinMoviePage(
                ok=True,
                total=2,
                items=(
                    JellyfinMovieItem(ID_A, _path(env, "Dup")),
                    JellyfinMovieItem(ID_B, _path(env, "Dup")),
                ),
            )
        ]
    )
    now = datetime(2026, 2, 1, tzinfo=UTC)
    links.refresh_links(env.cfg, client, database=env.db, now=now)
    row = _link(env, imp)
    assert row["item_id"] is None and row["attempts"] == 1
    assert row["next_check_at"] > links._iso(now)


def test_changed_index_mid_sweep_keeps_previous_link(env):
    _c, imp = _imported(env, "Kept", seen="2026-01-01T00:00:00.000000Z")
    with storage._tx(env.db, write=True) as db:
        links._sync_rows(db, "2000-01-01T00:00:00.000000Z")
        db.execute(
            "UPDATE media_links SET item_id = ? WHERE import_id = ?", (ID_A, imp)
        )
    first = JellyfinMoviePage(
        ok=True,
        total=300,
        items=tuple(JellyfinMovieItem(f"{n:032x}", f"/x/{n}.mkv") for n in range(200)),
    )
    changed = JellyfinMoviePage(ok=True, total=301, items=())
    summary = links.refresh_links(env.cfg, _Pages([first, changed]), database=env.db)
    assert summary.failed_reason == "index_changed"
    assert _link(env, imp)["item_id"] == ID_A


def test_stale_result_discarded_when_import_path_changes_during_lookup(env):
    cand, imp = _imported(env, "Moved", seen="2026-01-01T00:00:00.000000Z")

    class _Racing(_Pages):
        def movie_page(self, config, *, start_index, limit=200):
            with storage._tx(env.db, write=True) as db:
                db.execute(
                    "UPDATE candidate_files SET current_relpath = ? WHERE candidate_id = ?",
                    ("Movies/Elsewhere (2001)/Moved (2001).mkv", cand),
                )
                links._sync_rows(db, "2000-01-01T00:00:00.000000Z")
            return super().movie_page(config, start_index=start_index, limit=limit)

    client = _Racing(
        [
            JellyfinMoviePage(
                ok=True, total=1, items=(JellyfinMovieItem(ID_A, _path(env, "Moved")),)
            )
        ]
    )
    links.refresh_links(env.cfg, client, database=env.db)
    row = _link(env, imp)
    assert row["item_id"] is None and row["video_relpath"].startswith(
        "Movies/Elsewhere"
    )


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
        links._sync_rows(db, "2000-01-01T00:00:00.000000Z")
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
    u = uploads.Uploads(
        config_loader=lambda: env.cfg,
        mount_guard_factory=env.guard,
        database=env.db,
        owner=owner,
        reconcile=recon,
    )
    view, _ = u.create(str(uuid.uuid4()), "Late (2024).mkv", 3)
    w = u.begin_chunk(view.id, 0, 3)
    w.write(b"abc")
    w.commit()
    w.close(committed=True)
    u.commit_intent(view.id)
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
