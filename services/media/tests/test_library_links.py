"""NM-309 library listing and native Jellyfin links."""

from __future__ import annotations

import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from media_upload_env import Env, make_env
from nm_svc_media import links, storage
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
        links._seed_rows(db, "2000-01-01T00:00:00.000000Z", str(env.root))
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


def _app(env: Env, cfg=None):
    return create_app(
        config_loader=lambda: cfg or env.cfg,
        mount_checker=lambda _c: MountCheckResult(ok=True, layout_verified=True),
        jellyfin_prober=lambda _c: JellyfinProbeResult(state="reachable"),
        database=env.db,
        enable_scheduler=False,
        mount_guard_factory=env.guard,
        upload_owner=threading.Lock(),
    )


def test_a_new_media_root_hides_old_links_and_looks_up_the_new_path(env):
    _cand, imp = _imported(env, "Moved", seen="2026-01-01T00:00:00.000000Z")
    lib = _Library([JellyfinMovieItem(ID_A, _path(env, "Moved"))])
    now = datetime.now(UTC)
    assert links.refresh_links(env.cfg, lib, database=env.db, now=now).linked == 1
    moved = env.tmp / "destination"  # the drive move: same relative tree, new root
    cfg = replace(env.cfg, root=moved)
    lib.items = [JellyfinMovieItem(ID_B, f"{moved}/{_link(env, imp)['video_relpath']}")]

    def shown(cfg) -> tuple[str, str | None]:
        with TestClient(_app(env, cfg)) as c:
            (row,) = c.get("/media/api/library").json()["library"]["items"]
        return row["link_state"], row["jellyfin_url"]

    assert shown(cfg) == ("pending", None), "an old root's item was served as ready"
    later = now + timedelta(minutes=1)
    assert links.refresh_links(cfg, lib, database=env.db, now=later).linked == 1
    state, url = shown(cfg)
    assert state == "ready" and url is not None and url.endswith(ID_B)


def test_library_sections_keyset_paging_and_links(env):
    ids = []
    for n in range(3):
        cid, imp = _imported(env, f"Film{n}", seen=f"2026-01-0{n + 1}T00:00:00.000000Z")
        ids.append(cid)
    with storage._tx(env.db, write=True) as db:
        links._seed_rows(db, "2000-01-01T00:00:00.000000Z", str(env.root))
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


def test_an_imported_row_shows_its_folder_files_and_delivery_problems(env):
    """Imported rows have no pane: the row itself carries what the pane used to show."""
    seen = "2026-01-01T00:00:00.000000Z"
    _cand, imp = _imported(env, "Dune", seen=seen)
    retry = "2026-01-01T00:05:00.000000Z"
    with storage._tx(env.db, write=True) as db:
        db.executemany(
            "INSERT INTO delivery_outbox (import_id, kind, state, attempts,"
            " next_attempt_at, last_error_code, delivered_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    imp,
                    "jellyfin_refresh",
                    "pending",
                    3,
                    retry,
                    "destination_mismatch",
                    None,
                ),
                (imp, "timeline_post", "pending", 0, retry, None, None),
            ],
        )
    with TestClient(_app(env)) as c:
        (row,) = c.get("/media/api/library").json()["library"]["items"]
    assert row["folder"] == "Movies/Dune (2001)"
    assert row["imported_at"] == seen
    assert row["files"] == [{"kind": "video", "name": "Dune (2001).mkv"}]
    assert row["files_truncated"] is False
    # A pending delivery that has not failed yet is not a problem.
    assert row["delivery_problems"] == [
        {
            "kind": "jellyfin_refresh",
            "code": "destination_mismatch",
            "next_attempt_at": retry,
        }
    ]
