"""Focused end-to-end C1 reconciler tests: stability, hashing, decisions, dedupe, and zero mutation."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import stat
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import pytest
from nm_svc_media import storage
from nm_svc_media.config import (
    ENV_JELLYFIN_API_KEY,
    ENV_JELLYFIN_API_ORIGIN,
    ENV_MEDIA_ROOT,
    ENV_MEDIA_STABLE_SECONDS,
    ENV_MEDIA_VOLUME_UUID,
    MediaConfig,
    load_config,
)
from nm_svc_media.jellyfin import (
    JellyfinClient,
    JellyfinMovieMatch,
    JellyfinSearchResult,
)
from nm_svc_media.model import (
    CandidateFileInput,
    extract_review_placement_plan,
    import_staging_relpath,
    review_staging_relpath,
    review_target_relpath,
)
from nm_svc_media.mount import BootVolumeFacts, MountGuard
from nm_svc_media.reconciler import reconcile_once as _reconcile_once

# C1 isolation tests prove discovery/stability/matching/planning never mutates the filesystem.
reconcile_once = partial(_reconcile_once, execute_plans=False, deliver_outboxes=False)

TEST_UUID = "11111111-2222-4333-8444-555555555555"
BOOT_GROUP_ID = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"
TEST_API_KEY = "test-reconciler-token-7777"


class _FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = (
            datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC) if start is None else start
        )

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: int) -> None:
        self.current += timedelta(seconds=seconds)


class _StubJellyfin(JellyfinClient):
    def __init__(self, responses: dict[tuple[str, int], JellyfinSearchResult]) -> None:
        super().__init__()
        self._responses = responses
        self.calls: list[tuple[str, int]] = []

    def search_movies(
        self, config: MediaConfig, *, title: str, year: int
    ) -> JellyfinSearchResult:
        del config
        self.calls.append((title, year))
        return self._responses.get(
            (title, year), JellyfinSearchResult(ok=True, items=())
        )


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int, int, int, int]]:
    """Snapshot every path under `root` (type, dev, ino, size, mtime_ns) without following links."""
    snap: dict[str, tuple[int, int, int, int, int]] = {}
    for current, dirs, files in os.walk(root, followlinks=False):
        cur_path = Path(current)
        for name in sorted(dirs) + sorted(files):
            full = cur_path / name
            st = os.lstat(full)
            rel = full.relative_to(root).as_posix()
            snap[rel] = (
                stat.S_IFMT(st.st_mode),
                st.st_dev,
                st.st_ino,
                st.st_size,
                st.st_mtime_ns,
            )
    return snap


def _setup_env(
    tmp_path: Path, *, stable_seconds: int = 120
) -> tuple[Path, Path, MediaConfig, MountGuard]:
    mount_point = (tmp_path / "ext_vol").resolve()
    mount_point.mkdir()
    media_root = mount_point / "media"
    db_path = tmp_path / "data" / "media.db"
    storage.initialize(db_path)

    cfg = load_config(
        {
            ENV_MEDIA_ROOT: str(media_root),
            ENV_MEDIA_VOLUME_UUID: TEST_UUID,
            ENV_MEDIA_STABLE_SECONDS: str(stable_seconds),
            ENV_JELLYFIN_API_ORIGIN: "http://127.0.0.1:8096",
            ENV_JELLYFIN_API_KEY: TEST_API_KEY,
        }
    )
    mount_dev = os.lstat(mount_point).st_dev
    plist_info = {
        "MountPoint": str(mount_point),
        "VolumeUUID": TEST_UUID,
        "Bootable": False,
        "SystemImage": False,
        "OSInternalMedia": False,
        "Locked": False,
        "WritableVolume": True,
        "APFSVolumeGroupID": "12345678-1234-4123-8123-1234567890AB",
    }
    boot_facts = BootVolumeFacts(
        boot_devs=frozenset({mount_dev + 999}),
        volume_group_id=BOOT_GROUP_ID,
    )
    guard = MountGuard(
        cfg,
        disk_info_reader=lambda _target: plist_info,
        boot_facts_reader=lambda: boot_facts,
        free_bytes_reader=lambda _fd: 500_000_000_000,
        platform_name="darwin",
    )
    assert guard.init_layout().ok
    return media_root, db_path, cfg, guard


def test_stability_two_scans_interval_and_resets_with_no_fs_mutation(tmp_path: Path):
    media_root, db_path, cfg, guard = _setup_env(tmp_path, stable_seconds=60)
    incoming = media_root / "incoming"
    video = incoming / "Amber Horizon (2001).mkv"
    video.write_bytes(b"initial-video-bytes")

    clock = _FakeClock()
    jf = _StubJellyfin(
        {
            ("Amber Horizon", 2001): JellyfinSearchResult(
                ok=True,
                items=(
                    JellyfinMovieMatch(
                        title="Amber Horizon",
                        year=2001,
                        provider_kind="tmdb",
                        provider_id="1001",
                    ),
                ),
            )
        }
    )

    def run_pass():
        before = _snapshot_tree(media_root)
        summary = reconcile_once(
            config_loader=lambda: cfg,
            mount_guard_factory=lambda _c: guard,
            jellyfin_client=jf,
            database=db_path,
            now_fn=clock,
        )
        assert _snapshot_tree(media_root) == before
        return summary

    # Scan 1 (t=0): creates observing candidate, never hashes or queries Jellyfin.
    s1 = run_pass()
    assert s1.observing == 1
    assert s1.planned_imports == 0
    assert jf.calls == []
    cands = storage.list_active_candidates(database=db_path)
    assert len(cands) == 1
    cid = cands[0].id
    assert re.fullmatch(r"[0-9a-f]{32}", cid)
    assert cands[0].state == "observing"

    # Scan 2 (t=59): still below stable_seconds=60 -> stays observing, same random ID.
    clock.advance(59)
    s2 = run_pass()
    assert s2.observing == 1
    assert s2.planned_imports == 0
    assert storage.get_candidate(cid, database=db_path).state == "observing"

    # Size change resets stability timer at t=60.
    clock.advance(1)
    with video.open("ab") as fh:
        fh.write(b"-more-bytes")
    s3 = run_pass()
    assert s3.observing == 1
    assert s3.planned_imports == 0
    c_after_size = storage.get_candidate(cid, database=db_path)
    assert c_after_size.state == "observing"
    assert c_after_size.stable_since == "2026-06-01T12:01:00.000000Z"

    # Mtime change resets stability timer at t=110.
    clock.advance(50)
    st = os.lstat(video)
    os.utime(video, ns=(st.st_mtime_ns + 5_000_000, st.st_mtime_ns + 5_000_000))
    s4 = run_pass()
    assert s4.observing == 1
    c_after_mtime = storage.get_candidate(cid, database=db_path)
    assert c_after_mtime.stable_since == "2026-06-01T12:01:50.000000Z"

    # Group membership change (companion subtitle arrives) resets stability at t=160.
    clock.advance(50)
    sub = incoming / "Amber Horizon (2001).en.forced.srt"
    sub.write_bytes(b"1\n00:00:01,000 --> 00:00:02,000\nHello\n")
    s5 = run_pass()
    assert s5.observing == 1
    c_after_sub = storage.get_candidate(cid, database=db_path)
    assert len(c_after_sub.files) == 2
    assert c_after_sub.stable_since == "2026-06-01T12:02:40.000000Z"

    # Wait 59s -> still observing.
    clock.advance(59)
    assert run_pass().observing == 1
    assert jf.calls == []

    # Wait 1 more second (total 60s unchanged across >= 2 scans) -> hashes, matches, auto-plans!
    clock.advance(1)
    s6 = run_pass()
    assert s6.planned_imports == 1
    assert s6.planned_reviews == 0
    assert jf.calls == [("Amber Horizon", 2001)]

    planned = storage.get_candidate(cid, database=db_path)
    assert planned.state == "queued"
    assert planned.location == "incoming"
    assert planned.review_reason is None
    assert planned.proposed_title == "Amber Horizon"
    assert planned.proposed_year == 2001
    assert len(planned.files) == 2

    plan = storage.get_import_plan(cid, database=db_path)
    assert plan is not None
    assert plan.phase == "planned"
    assert plan.staging_relpath == import_staging_relpath(cid)
    assert plan.target_dir_relpath == "Movies/Amber Horizon (2001)"
    assert plan.target_relpath == "Movies/Amber Horizon (2001)/Amber Horizon (2001).mkv"
    assert plan.provider_kind == "tmdb"
    assert plan.provider_id == "1001"

    file_by_rel = {f.current_relpath: f for f in planned.files}
    assert file_by_rel["incoming/Amber Horizon (2001).mkv"].dest_basename == (
        "Amber Horizon (2001).mkv"
    )
    assert (
        file_by_rel["incoming/Amber Horizon (2001).mkv"].sha256
        == hashlib.sha256(video.read_bytes()).hexdigest()
    )
    assert file_by_rel["incoming/Amber Horizon (2001).en.forced.srt"].dest_basename == (
        "Amber Horizon (2001).en.forced.srt"
    )
    assert (
        file_by_rel["incoming/Amber Horizon (2001).en.forced.srt"].sha256
        == hashlib.sha256(sub.read_bytes()).hexdigest()
    )

    # Subsequent pass with unchanged files keeps the exact same planned candidate & ID, no re-query.
    clock.advance(60)
    s7 = run_pass()
    assert s7.planned_imports == 0
    assert s7.conflicts == 0
    assert len(jf.calls) == 1


def test_mutation_during_hash_restarts_observation_or_conflicts_on_inode_swap(
    tmp_path: Path,
):
    media_root, db_path, cfg, guard = _setup_env(tmp_path, stable_seconds=30)
    incoming = media_root / "incoming"
    video = incoming / "Glass Harbor (2014).mkv"
    video.write_bytes(b"payload-bytes")

    clock = _FakeClock()
    jf = _StubJellyfin(
        {
            ("Glass Harbor", 2014): JellyfinSearchResult(
                ok=True,
                items=(JellyfinMovieMatch(title="Glass Harbor", year=2014),),
            )
        }
    )

    # Scan 1: observe.
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    cid = storage.list_active_candidates(database=db_path)[0].id

    # Advance past stable_seconds, then mutate file in-place mid-hash.
    clock.advance(30)
    mutated = False

    def mutate_in_place(_rel: str, _chunk: int) -> None:
        nonlocal mutated
        if not mutated:
            mutated = True
            with video.open("ab") as fh:
                fh.write(b"-appended-during-hash")

    s2 = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
        on_hash_chunk=mutate_in_place,
    )
    assert s2.observing == 1
    assert s2.planned_imports == 0
    assert jf.calls == []
    restarted = storage.get_candidate(cid, database=db_path)
    assert restarted.state == "observing"
    assert restarted.files[0].sha256 is None
    assert restarted.stable_since == "2026-06-01T12:00:30.000000Z"

    # Now advance 30s and atomically replace with a NEW inode mid-hash -> old row conflicts!
    clock.advance(30)
    swapped = False

    def replace_inode_mid_hash(_rel: str, _chunk: int) -> None:
        nonlocal swapped
        if not swapped:
            swapped = True
            tmp_file = tmp_path / "replacement.mkv"
            tmp_file.write_bytes(b"new-inode-bytes")
            os.replace(tmp_file, video)

    s3 = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
        on_hash_chunk=replace_inode_mid_hash,
    )
    assert s3.conflicts == 1
    assert s3.planned_imports == 0
    assert storage.get_candidate(cid, database=db_path).state == "conflict"

    # Next scan discovers the replacement as a brand-new random observing candidate.
    clock.advance(10)
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    active = storage.list_active_candidates(database=db_path)
    assert len(active) == 1
    assert active[0].id != cid
    assert active[0].state == "observing"


@pytest.mark.parametrize(
    ("label", "files", "jf_responses", "preexisting_movie_dir", "expected_reason"),
    [
        ("title_missing", ["(2001).mkv"], {}, None, "title_missing"),
        ("year_missing", ["Silent Lantern.mkv"], {}, None, "year_missing"),
        (
            "zero_results_no_match",
            ["Silent Lantern (2008).mkv"],
            {("Silent Lantern", 2008): JellyfinSearchResult(ok=True, items=())},
            None,
            "no_match",
        ),
        (
            "many_exact_ambiguous",
            ["Silent Lantern (2008).mkv"],
            {
                ("Silent Lantern", 2008): JellyfinSearchResult(
                    ok=True,
                    items=(
                        JellyfinMovieMatch(
                            title="Silent Lantern", year=2008, provider_id="1"
                        ),
                        JellyfinMovieMatch(
                            title="Silent Lantern", year=2008, provider_id="2"
                        ),
                    ),
                )
            },
            None,
            "ambiguous_match",
        ),
        (
            "provider_outage_metadata_unavailable",
            ["Silent Lantern (2008).mkv"],
            {
                ("Silent Lantern", 2008): JellyfinSearchResult(
                    ok=False, reason="jellyfin_unreachable"
                )
            },
            None,
            "metadata_unavailable",
        ),
        (
            "existing_movies_target_name_collision",
            ["Silent Lantern (2008).mkv", "Silent Lantern (2008).en.srt"],
            {
                ("Silent Lantern", 2008): JellyfinSearchResult(
                    ok=True,
                    items=(JellyfinMovieMatch(title="Silent Lantern", year=2008),),
                )
            },
            "Silent Lantern (2008)",
            "name_collision",
        ),
        (
            "orphan_subtitle_review",
            ["Orphan Caption (2008).srt"],
            {},
            None,
            "no_match",
        ),
    ],
)
def test_c1_review_placement_plan_matrix_and_zero_mutation(
    tmp_path: Path,
    label: str,
    files: list[str],
    jf_responses: dict[tuple[str, int], JellyfinSearchResult],
    preexisting_movie_dir: str | None,
    expected_reason: str,
):
    del label
    media_root, db_path, cfg, guard = _setup_env(tmp_path, stable_seconds=30)
    incoming = media_root / "incoming"
    expected_hashes: dict[str, str] = {}
    for name in files:
        data = f"data-{name}".encode()
        (incoming / name).write_bytes(data)
        expected_hashes[f"incoming/{name}"] = hashlib.sha256(data).hexdigest()

    if preexisting_movie_dir is not None:
        (media_root / "Movies" / preexisting_movie_dir).mkdir()

    clock = _FakeClock()
    jf = _StubJellyfin(jf_responses)
    before = _snapshot_tree(media_root)

    # Scan 1: observe.
    s1 = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    assert s1.observing == 1
    assert _snapshot_tree(media_root) == before

    # Scan 2 (after stable_seconds): commit immutable C2 review placement plan.
    clock.advance(30)
    s2 = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    assert s2.planned_reviews == 1
    assert s2.planned_imports == 0
    assert _snapshot_tree(media_root) == before

    cands = storage.list_active_candidates(database=db_path)
    assert len(cands) == 1
    cand = cands[0]
    assert cand.state == "staging"
    assert cand.location == "incoming"
    assert cand.review_reason == expected_reason
    assert storage.get_import_plan(cand.id, database=db_path) is None

    # Validate complete immutable C2 review placement plan shape.
    plan = extract_review_placement_plan(cand)
    assert plan.candidate_id == cand.id
    assert plan.review_reason == expected_reason
    assert plan.staging_relpath == review_staging_relpath(cand.id)
    assert plan.review_relpath == review_target_relpath(cand.id)
    assert len(plan.members) == len(files)
    assert [m.current_relpath for m in plan.members] == sorted(expected_hashes.keys())
    for member in plan.members:
        assert member.source_relpath == member.current_relpath
        assert member.dest_basename == Path(member.current_relpath).name
        assert member.capture_phase == "source"
        assert member.sha256 == expected_hashes[member.current_relpath]


def test_provider_outage_does_not_block_other_groups_and_no_retry_storm(tmp_path: Path):
    media_root, db_path, cfg, guard = _setup_env(tmp_path, stable_seconds=30)
    incoming = media_root / "incoming"
    (incoming / "First Signal (2001).mkv").write_bytes(b"first")
    (incoming / "Second Signal (2002).mkv").write_bytes(b"second")

    clock = _FakeClock()
    jf = _StubJellyfin(
        {
            ("First Signal", 2001): JellyfinSearchResult(
                ok=False, reason="jellyfin_timeout"
            ),
            ("Second Signal", 2002): JellyfinSearchResult(
                ok=True,
                items=(JellyfinMovieMatch(title="Second Signal", year=2002),),
            ),
        }
    )

    before = _snapshot_tree(media_root)
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    clock.advance(30)
    s2 = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    assert _snapshot_tree(media_root) == before
    assert s2.planned_reviews == 1
    assert s2.planned_imports == 1
    # Exactly one Jellyfin call per movie (no blocking retry loop).
    assert jf.calls == [("First Signal", 2001), ("Second Signal", 2002)]

    by_source = {
        c.source_relpath: c for c in storage.list_active_candidates(database=db_path)
    }
    assert by_source["incoming/First Signal (2001).mkv"].state == "staging"
    assert (
        by_source["incoming/First Signal (2001).mkv"].review_reason
        == "metadata_unavailable"
    )
    assert by_source["incoming/Second Signal (2002).mkv"].state == "queued"


def test_duplicate_incoming_targets_second_gets_name_collision_review_plan(
    tmp_path: Path,
):
    media_root, db_path, cfg, guard = _setup_env(tmp_path, stable_seconds=30)
    incoming = media_root / "incoming"
    (incoming / "Velvet Compass (2018).mkv").write_bytes(b"mkv-version")
    (incoming / "Velvet Compass (2018).mp4").write_bytes(b"mp4-version")

    clock = _FakeClock()
    jf = _StubJellyfin(
        {
            ("Velvet Compass", 2018): JellyfinSearchResult(
                ok=True,
                items=(JellyfinMovieMatch(title="Velvet Compass", year=2018),),
            )
        }
    )

    before = _snapshot_tree(media_root)
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    clock.advance(30)
    s2 = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    assert _snapshot_tree(media_root) == before
    assert s2.planned_imports == 1
    assert s2.planned_reviews == 1

    by_source = {
        c.source_relpath: c for c in storage.list_active_candidates(database=db_path)
    }
    assert by_source["incoming/Velvet Compass (2018).mkv"].state == "queued"
    assert by_source["incoming/Velvet Compass (2018).mp4"].state == "staging"
    assert (
        by_source["incoming/Velvet Compass (2018).mp4"].review_reason
        == "name_collision"
    )


def test_random_id_reuse_and_new_candidate_after_terminal_path_and_inode_reuse(
    tmp_path: Path,
):
    media_root, db_path, cfg, guard = _setup_env(tmp_path, stable_seconds=30)
    incoming = media_root / "incoming"
    video = incoming / "Northward Signal (2020).mkv"
    video.write_bytes(b"stable-bytes")
    orig_st = os.lstat(video)

    clock = _FakeClock()
    jf = _StubJellyfin({})  # zero match -> review placement plan

    # Scan 1 + Scan 2: creates random candidate ID c1 and commits review plan.
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    c1 = storage.list_active_candidates(database=db_path)[0]
    clock.advance(30)
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    c1_planned = storage.get_candidate(c1.id, database=db_path)
    assert c1_planned.state == "staging"
    assert c1_planned.id == c1.id

    # Mark c1 terminal (`failed`), leaving the exact same path AND inode on disk.
    storage.transition_candidate_state(
        c1.id,
        expected_version=c1_planned.version,
        new_state="failed",
        database=db_path,
    )
    assert os.lstat(video).st_ino == orig_st.st_ino

    # Next scan creates a brand-new random candidate ID c2 for the reused path+inode.
    clock.advance(10)
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    active = storage.list_active_candidates(database=db_path)
    assert len(active) == 1
    c2 = active[0]
    assert c2.id != c1.id
    assert c2.state == "observing"

    # Replace inode while c2 is observing -> c2 becomes terminal conflict and c3 starts fresh!
    tmp_replacement = tmp_path / "new_copy.mkv"
    tmp_replacement.write_bytes(b"replacement-bytes")
    os.replace(tmp_replacement, video)
    clock.advance(10)
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    assert storage.get_candidate(c2.id, database=db_path).state == "conflict"
    active_after = storage.list_active_candidates(database=db_path)
    assert len(active_after) == 1
    c3 = active_after[0]
    assert len({c1.id, c2.id, c3.id}) == 3
    assert c3.state == "observing"


def test_owned_review_directory_verification_and_conflict_on_mutation(
    tmp_path: Path, caplog
):
    media_root, db_path, cfg, guard = _setup_env(tmp_path, stable_seconds=30)
    review_root = media_root / "review"

    # Create a placed review candidate directly in storage and on disk.
    seed_cand = storage.create_observed_candidate(
        source_relpath="incoming/Sample (2005).mkv",
        files=[
            CandidateFileInput(
                kind="video",
                current_relpath="incoming/Sample (2005).mkv",
                source_dev=1,
                source_ino=1,
                size=1,
                mtime_ns=1,
            )
        ],
        state="failed",
        location="incoming",
        database=db_path,
    )
    del seed_cand

    placed_dir = review_root / ("e" * 32)
    placed_dir.mkdir()
    placed_file = placed_dir / "Placed Film (2005).mkv"
    placed_file.write_bytes(b"placed-bytes")
    st = os.lstat(placed_file)

    # Create candidate first, then rename directory to match its random ID.
    cand = storage.create_observed_candidate(
        source_relpath="incoming/Placed Film (2005).mkv",
        files=[
            CandidateFileInput(
                kind="video",
                current_relpath="review/placeholder/Placed Film (2005).mkv",
                source_dev=st.st_dev,
                source_ino=st.st_ino,
                size=st.st_size,
                mtime_ns=st.st_mtime_ns,
                sha256=hashlib.sha256(b"placed-bytes").hexdigest(),
                capture_phase="captured",
                source_relpath="incoming/Placed Film (2005).mkv",
                dest_basename="Placed Film (2005).mkv",
            )
        ],
        state="review",
        location="review",
        review_reason="no_match",
        database=db_path,
    )
    real_review_dir = review_root / cand.id
    placed_dir.rename(real_review_dir)
    # Fix current_relpath in DB to the exact random candidate review path.
    with storage._tx(db_path, write=True) as db:
        db.execute(
            "UPDATE candidate_files SET current_relpath = ? WHERE candidate_id = ?",
            (f"review/{cand.id}/Placed Film (2005).mkv", cand.id),
        )

    clock = _FakeClock()
    jf = _StubJellyfin({})

    with caplog.at_level(logging.DEBUG, logger="nm_core.media"):
        before = _snapshot_tree(media_root)
        s1 = reconcile_once(
            config_loader=lambda: cfg,
            mount_guard_factory=lambda _c: guard,
            jellyfin_client=jf,
            database=db_path,
            now_fn=clock,
        )
        assert _snapshot_tree(media_root) == before
        assert s1.review_verified == 1
        assert s1.conflicts == 0
        assert storage.get_candidate(cand.id, database=db_path).state == "review"

        # Mutate the file inside review/<id>/ -> C1 detects mismatch and marks conflict.
        with (real_review_dir / "Placed Film (2005).mkv").open("ab") as fh:
            fh.write(b"-tampered")
        before_2 = _snapshot_tree(media_root)
        s2 = reconcile_once(
            config_loader=lambda: cfg,
            mount_guard_factory=lambda _c: guard,
            jellyfin_client=jf,
            database=db_path,
            now_fn=clock,
        )
        assert _snapshot_tree(media_root) == before_2
        assert s2.conflicts == 1
        assert storage.get_candidate(cand.id, database=db_path).state == "conflict"

    # Privacy check: logs never contain secrets, UUIDs, absolute paths, or movie titles.
    for canary in (TEST_UUID, TEST_API_KEY, str(media_root), "Placed Film"):
        assert canary not in caplog.text


def test_ambiguous_subtitle_claim_routes_all_contestants_to_review(tmp_path: Path):
    media_root, db_path, cfg, guard = _setup_env(tmp_path, stable_seconds=30)
    incoming = media_root / "incoming"
    (incoming / "Copper Meridian (2012).mkv").write_bytes(b"mkv")
    (incoming / "Copper Meridian (2012).mp4").write_bytes(b"mp4")
    (incoming / "Copper Meridian (2012).en.srt").write_bytes(b"sub")

    clock = _FakeClock()
    jf = _StubJellyfin(
        {
            ("Copper Meridian", 2012): JellyfinSearchResult(
                ok=True,
                items=(JellyfinMovieMatch(title="Copper Meridian", year=2012),),
            )
        }
    )

    before = _snapshot_tree(media_root)
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    clock.advance(30)
    s2 = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    assert _snapshot_tree(media_root) == before
    assert s2.planned_reviews == 3
    assert s2.planned_imports == 0
    assert jf.calls == []

    active = storage.list_active_candidates(database=db_path)
    assert len(active) == 3
    for cand in active:
        assert cand.state == "staging"
        assert cand.location == "incoming"
        assert cand.review_reason == "ambiguous_match"
        plan = extract_review_placement_plan(cand)
        assert len(plan.members) == 1


def test_orphan_subtitle_claimed_by_arriving_video_and_planned_source_replacement(
    tmp_path: Path,
):
    media_root, db_path, cfg, guard = _setup_env(tmp_path, stable_seconds=30)
    incoming = media_root / "incoming"
    sub = incoming / "Copper Meridian (2012).en.srt"
    sub.write_bytes(b"sub-bytes")

    clock = _FakeClock()
    jf = _StubJellyfin(
        {
            ("Copper Meridian", 2012): JellyfinSearchResult(
                ok=True,
                items=(JellyfinMovieMatch(title="Copper Meridian", year=2012),),
            )
        }
    )

    # Scan 1: subtitle arrives alone as orphan observing candidate.
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    orphan_id = storage.list_active_candidates(database=db_path)[0].id

    # Scan 2 (t=10): matching video arrives -> orphan transitions to conflict, new group observes!
    clock.advance(10)
    video = incoming / "Copper Meridian (2012).mkv"
    video.write_bytes(b"video-v1")
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    assert storage.get_candidate(orphan_id, database=db_path).state == "conflict"
    active = storage.list_active_candidates(database=db_path)
    assert len(active) == 1
    movie_id = active[0].id
    assert movie_id != orphan_id
    assert len(active[0].files) == 2

    # Scan 3 (t=40): group stabilizes and commits import plan (`queued`).
    clock.advance(30)
    s3 = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    assert s3.planned_imports == 1
    assert storage.get_candidate(movie_id, database=db_path).state == "queued"
    assert storage.get_import_plan(movie_id, database=db_path) is not None

    # Before C2 captures, source video is replaced on disk -> old queued plan cancels & conflicts,
    # and replacement can stabilize and claim the same target directory cleanly!
    tmp_v2 = tmp_path / "video_v2.mkv"
    tmp_v2.write_bytes(b"video-v2-replacement")
    os.replace(tmp_v2, video)
    clock.advance(10)
    s4 = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    assert s4.conflicts == 1
    assert s4.observing == 1
    assert storage.get_candidate(movie_id, database=db_path).state == "conflict"
    assert storage.get_import_plan(movie_id, database=db_path) is None

    new_id = storage.list_active_candidates(database=db_path)[0].id
    assert new_id != movie_id
    clock.advance(30)
    s5 = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    assert s5.planned_imports == 1
    assert storage.get_candidate(new_id, database=db_path).state == "queued"
    assert storage.get_import_plan(new_id, database=db_path) is not None


def test_blocked_mount_invalid_config_and_captured_guard(tmp_path: Path):
    from nm_core.scheduler import _resolve
    from nm_svc_media.model import ConflictError

    # Scheduler target resolves as a zero-argument synchronous callable.
    callback = _resolve("nm_svc_media.reconciler:reconcile_scheduled")
    assert callable(callback)

    db_path = tmp_path / "data" / "media.db"
    storage.initialize(db_path)

    # Blocked mount skips cleanly without creating paths or DB rows.
    missing_root = tmp_path / "unmounted" / "media"
    blocked_cfg = load_config({ENV_MEDIA_ROOT: str(missing_root)})
    s_blocked = reconcile_once(
        config_loader=lambda: blocked_cfg,
        mount_guard_factory=MountGuard,
        jellyfin_client=_StubJellyfin({}),
        database=db_path,
    )
    assert s_blocked.skipped_reason == "volume_uuid_missing"
    assert not missing_root.exists()
    assert storage.list_active_candidates(database=db_path) == ()

    # Invalid stable_seconds config skips cleanly.
    bad_cfg = load_config({ENV_MEDIA_STABLE_SECONDS: "5"})
    s_bad = reconcile_once(
        config_loader=lambda: bad_cfg,
        mount_guard_factory=MountGuard,
        jellyfin_client=_StubJellyfin({}),
        database=db_path,
    )
    assert s_bad.skipped_reason == "config_invalid"

    # C1 storage refuses to mark a candidate with captured files as conflict.
    captured_cand = storage.create_observed_candidate(
        source_relpath="incoming/Captured (2001).mkv",
        files=[
            CandidateFileInput(
                kind="video",
                current_relpath=".staging/abcd/Captured (2001).mkv",
                source_dev=1,
                source_ino=2,
                size=10,
                mtime_ns=100,
                sha256="a" * 64,
                capture_phase="captured",
                source_relpath="incoming/Captured (2001).mkv",
                dest_basename="Captured (2001).mkv",
            )
        ],
        state="staging",
        location="staging",
        database=db_path,
    )
    with pytest.raises(ConflictError) as exc:
        storage.mark_candidate_conflict(
            captured_cand.id,
            expected_version=captured_cand.version,
            database=db_path,
        )
    assert exc.value.code == "captured_candidate_conflict"


def test_member_one_mutating_while_member_two_hashes_aborts_plan_commit(
    tmp_path: Path,
):
    media_root, db_path, cfg, guard = _setup_env(tmp_path, stable_seconds=30)
    incoming = media_root / "incoming"
    # Sorted relpath order: `.mkv` (member 1) hashes before `.srt` (member 2).
    video = incoming / "Amber Horizon (2001).mkv"
    sub = incoming / "Amber Horizon (2001).srt"
    video.write_bytes(b"video-v1-bytes")
    sub.write_bytes(b"subtitle-v1-bytes")

    clock = _FakeClock()
    jf = _StubJellyfin(
        {
            ("Amber Horizon", 2001): JellyfinSearchResult(
                ok=True,
                items=(JellyfinMovieMatch(title="Amber Horizon", year=2001),),
            )
        }
    )

    # Scan 1: observe group.
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    cid = storage.list_active_candidates(database=db_path)[0].id

    # Scan 2: while member 2 (.srt) is hashing, member 1 (.mkv) mutates in-place.
    clock.advance(30)
    mutated = False

    def mutate_member_one_during_member_two(rel: str, _chunk: int) -> None:
        nonlocal mutated
        if rel == "incoming/Amber Horizon (2001).srt" and not mutated:
            mutated = True
            with video.open("ab") as fh:
                fh.write(b"-mutated-while-sub-hashed")

    s2 = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
        on_hash_chunk=mutate_member_one_during_member_two,
    )
    assert mutated is True
    assert s2.planned_imports == 0
    assert s2.planned_reviews == 0
    assert s2.observing == 1
    assert jf.calls == []
    assert storage.get_import_plan(cid, database=db_path) is None
    restarted = storage.get_candidate(cid, database=db_path)
    assert restarted.state == "observing"
    assert restarted.stable_since == "2026-06-01T12:00:30.000000Z"
    assert all(f.sha256 is None for f in restarted.files)

    # Scan 3: while member 2 (.srt) is hashing, member 1 (.mkv) is replaced with a new inode.
    clock.advance(30)
    swapped = False

    def swap_member_one_during_member_two(rel: str, _chunk: int) -> None:
        nonlocal swapped
        if rel == "incoming/Amber Horizon (2001).srt" and not swapped:
            swapped = True
            replacement = tmp_path / "replacement_video.mkv"
            replacement.write_bytes(b"replaced-video-inode")
            os.replace(replacement, video)

    s3 = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
        on_hash_chunk=swap_member_one_during_member_two,
    )
    assert swapped is True
    assert s3.planned_imports == 0
    assert s3.planned_reviews == 0
    assert s3.conflicts == 1
    assert jf.calls == []
    assert storage.get_import_plan(cid, database=db_path) is None
    conflicted = storage.get_candidate(cid, database=db_path)
    assert conflicted.state == "conflict"
    assert conflicted.review_reason == "source_changed"


def test_mutation_during_provider_lookup_aborts_import_and_review_plan_commit(
    tmp_path: Path,
):
    media_root, db_path, cfg, guard = _setup_env(tmp_path, stable_seconds=30)
    incoming = media_root / "incoming"
    video = incoming / "Glass Harbor (2014).mkv"
    sub = incoming / "Glass Harbor (2014).en.srt"
    video.write_bytes(b"glass-video-v1")
    sub.write_bytes(b"glass-sub-v1")

    class _HookJellyfin(_StubJellyfin):
        def __init__(self, responses, hook):
            super().__init__(responses)
            self._hook = hook

        def search_movies(
            self, config: MediaConfig, *, title: str, year: int
        ) -> JellyfinSearchResult:
            res = super().search_movies(config, title=title, year=year)
            if self._hook is not None:
                self._hook(title, year)
            return res

    clock = _FakeClock()
    responses = {
        ("Glass Harbor", 2014): JellyfinSearchResult(
            ok=True,
            items=(JellyfinMovieMatch(title="Glass Harbor", year=2014),),
        ),
        ("Silent Lantern", 2008): JellyfinSearchResult(ok=True, items=()),
    }

    # Scan 1: observe Glass Harbor group.
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=_StubJellyfin(responses),
        database=db_path,
        now_fn=clock,
    )
    cid = storage.list_active_candidates(database=db_path)[0].id

    def append_bytes(path: Path, payload: bytes) -> None:
        with path.open("ab") as fh:
            fh.write(payload)

    # Scan 2: companion subtitle mutates in-place during provider lookup -> resets observation.
    clock.advance(30)
    jf_sub_mut = _HookJellyfin(
        responses,
        lambda _t, _y: append_bytes(sub, b"-edited-during-lookup"),
    )
    s2 = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf_sub_mut,
        database=db_path,
        now_fn=clock,
    )
    assert jf_sub_mut.calls == [("Glass Harbor", 2014)]
    assert s2.planned_imports == 0
    assert s2.observing == 1
    assert storage.get_import_plan(cid, database=db_path) is None
    restarted = storage.get_candidate(cid, database=db_path)
    assert restarted.state == "observing"
    assert restarted.stable_since == "2026-06-01T12:00:30.000000Z"
    assert all(f.sha256 is None for f in restarted.files)

    # Scan 3: primary video inode replaced during provider lookup -> marks conflict.
    clock.advance(30)

    def swap_primary(_t: str, _y: int) -> None:
        replacement = tmp_path / "glass_replacement.mkv"
        replacement.write_bytes(b"glass-video-replaced")
        os.replace(replacement, video)

    jf_swap = _HookJellyfin(responses, swap_primary)
    s3 = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf_swap,
        database=db_path,
        now_fn=clock,
    )
    assert jf_swap.calls == [("Glass Harbor", 2014)]
    assert s3.planned_imports == 0
    assert s3.conflicts == 1
    assert storage.get_import_plan(cid, database=db_path) is None
    conflicted = storage.get_candidate(cid, database=db_path)
    assert conflicted.state == "conflict"
    assert conflicted.review_reason == "source_changed"

    # Separate group on the review-plan path (zero provider matches): mutation during lookup
    # must also abort review-plan commit and reset observation instead of committing stale SHA.
    video.unlink()
    sub.unlink()
    review_video = incoming / "Silent Lantern (2008).mkv"
    review_video.write_bytes(b"silent-v1")
    clock.advance(10)
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=_StubJellyfin(responses),
        database=db_path,
        now_fn=clock,
    )
    review_cid = storage.list_active_candidates(database=db_path)[0].id

    clock.advance(30)
    jf_review_mut = _HookJellyfin(
        responses,
        lambda _t, _y: append_bytes(review_video, b"-mutated-before-review-commit"),
    )
    s4 = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf_review_mut,
        database=db_path,
        now_fn=clock,
    )
    assert jf_review_mut.calls == [("Silent Lantern", 2008)]
    assert s4.planned_reviews == 0
    assert s4.observing == 1
    review_cand = storage.get_candidate(review_cid, database=db_path)
    assert review_cand.state == "observing"
    assert all(f.sha256 is None for f in review_cand.files)


_PRECOMMIT_VALIDATION_CASES = [
    pytest.param(
        ("Amber Horizon (2001).mkv", "Amber Horizon (2001).srt"),
        True,
        None,
        None,
        "queued",
        1,
        0,
        0,
        0,
        1,
        (
            "incoming/Amber Horizon (2001).mkv",
            "incoming/Amber Horizon (2001).srt",
        ),
        id="normal_success",
    ),
    pytest.param(
        ("Amber Horizon (2001).mkv", "Amber Horizon (2001).srt"),
        True,
        "hash_second_member",
        "mutate_first_member",
        "observing",
        0,
        0,
        1,
        0,
        0,
        (
            "incoming/Amber Horizon (2001).mkv",
            "incoming/Amber Horizon (2001).srt",
        ),
        id="known_member_mutation_during_cross_member_hashing",
    ),
    pytest.param(
        ("Amber Horizon (2001).mkv", "Amber Horizon (2001).srt"),
        True,
        "hash_second_member",
        "add_companion_subtitle",
        "observing",
        0,
        0,
        1,
        0,
        0,
        (
            "incoming/Amber Horizon (2001).es.srt",
            "incoming/Amber Horizon (2001).mkv",
            "incoming/Amber Horizon (2001).srt",
        ),
        id="member_addition_during_cross_member_hashing",
    ),
    pytest.param(
        ("Amber Horizon (2001).srt",),
        True,
        "hash_second_member",
        "add_two_competing_videos",
        "observing",
        0,
        0,
        1,
        0,
        0,
        ("incoming/Amber Horizon (2001).srt",),
        id="group_kind_change_orphan_to_ambiguous_during_hashing",
    ),
    pytest.param(
        ("Amber Horizon (2001).srt",),
        True,
        "hash_second_member",
        "add_claiming_video",
        "conflict",
        0,
        0,
        0,
        1,
        0,
        ("incoming/Amber Horizon (2001).srt",),
        id="primary_role_lost_orphan_claimed_during_hashing",
    ),
    pytest.param(
        ("Amber Horizon (2001).mkv",),
        True,
        "provider_lookup",
        "add_companion_subtitle",
        "observing",
        0,
        0,
        1,
        0,
        1,
        (
            "incoming/Amber Horizon (2001).es.srt",
            "incoming/Amber Horizon (2001).mkv",
        ),
        id="member_addition_during_provider_lookup_import_path",
    ),
    pytest.param(
        ("Amber Horizon (2001).mkv",),
        False,
        "provider_lookup",
        "add_companion_subtitle",
        "observing",
        0,
        0,
        1,
        0,
        1,
        (
            "incoming/Amber Horizon (2001).es.srt",
            "incoming/Amber Horizon (2001).mkv",
        ),
        id="member_addition_during_provider_lookup_review_path",
    ),
    pytest.param(
        ("Amber Horizon (2001).mkv", "Amber Horizon (2001).srt"),
        True,
        "provider_lookup",
        "add_competing_video",
        "observing",
        0,
        0,
        1,
        0,
        1,
        ("incoming/Amber Horizon (2001).mkv",),
        id="competing_video_ambiguity_with_existing_sub_during_provider_lookup",
    ),
    pytest.param(
        ("Amber Horizon (2001).mkv",),
        True,
        "provider_lookup",
        "add_competing_video_and_subtitle",
        "observing",
        0,
        0,
        1,
        0,
        1,
        ("incoming/Amber Horizon (2001).mkv",),
        id="competing_video_and_sub_ambiguity_flag_during_provider_lookup",
    ),
    pytest.param(
        ("Amber Horizon (2001).mkv", "Amber Horizon (2001).srt"),
        True,
        "provider_lookup",
        "remove_companion_subtitle",
        "observing",
        0,
        0,
        1,
        0,
        1,
        ("incoming/Amber Horizon (2001).mkv",),
        id="companion_member_removal_during_provider_lookup",
    ),
    pytest.param(
        ("Amber Horizon (2001).mkv", "Amber Horizon (2001).srt"),
        True,
        "provider_lookup",
        "replace_companion_subtitle",
        "observing",
        0,
        0,
        1,
        0,
        1,
        (
            "incoming/Amber Horizon (2001).mkv",
            "incoming/Amber Horizon (2001).srt",
        ),
        id="companion_member_replacement_during_provider_lookup",
    ),
    pytest.param(
        ("Amber Horizon (2001).mkv", "Amber Horizon (2001).srt"),
        True,
        "provider_lookup",
        "remove_primary_video",
        "conflict",
        0,
        0,
        0,
        1,
        1,
        (
            "incoming/Amber Horizon (2001).mkv",
            "incoming/Amber Horizon (2001).srt",
        ),
        id="primary_member_removal_during_provider_lookup",
    ),
    pytest.param(
        ("Amber Horizon (2001).mkv", "Amber Horizon (2001).srt"),
        True,
        "provider_lookup",
        "replace_primary_video",
        "conflict",
        0,
        0,
        0,
        1,
        1,
        (
            "incoming/Amber Horizon (2001).mkv",
            "incoming/Amber Horizon (2001).srt",
        ),
        id="primary_member_replacement_during_provider_lookup",
    ),
]


@pytest.mark.parametrize(
    (
        "initial_files",
        "provider_matches",
        "hook_stage",
        "mutation_kind",
        "expected_state",
        "expected_planned_imports",
        "expected_planned_reviews",
        "expected_observing",
        "expected_conflicts",
        "expected_jf_calls",
        "expected_member_relpaths",
    ),
    _PRECOMMIT_VALIDATION_CASES,
)
def test_precommit_group_validation_matrix_through_reconcile_once(
    tmp_path: Path,
    initial_files: tuple[str, ...],
    provider_matches: bool,
    hook_stage: str | None,
    mutation_kind: str | None,
    expected_state: str,
    expected_planned_imports: int,
    expected_planned_reviews: int,
    expected_observing: int,
    expected_conflicts: int,
    expected_jf_calls: int,
    expected_member_relpaths: tuple[str, ...],
):
    media_root, db_path, cfg, guard = _setup_env(tmp_path, stable_seconds=30)
    incoming = media_root / "incoming"
    for name in initial_files:
        (incoming / name).write_bytes(f"initial-{name}".encode())

    video = incoming / "Amber Horizon (2001).mkv"
    sub = incoming / "Amber Horizon (2001).srt"
    orig_sub_ino = os.lstat(sub).st_ino if sub.exists() else None

    responses = {
        ("Amber Horizon", 2001): JellyfinSearchResult(
            ok=True,
            items=(
                (
                    JellyfinMovieMatch(
                        title="Amber Horizon",
                        year=2001,
                        provider_kind="tmdb",
                        provider_id="2001",
                    ),
                )
                if provider_matches
                else ()
            ),
        )
    }

    clock = _FakeClock()
    # Scan 1: establish initial observing candidate.
    s1 = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=_StubJellyfin(responses),
        database=db_path,
        now_fn=clock,
    )
    assert s1.observing == 1
    cid = storage.list_active_candidates(database=db_path)[0].id

    # Advance past stable_seconds so Scan 2 hashes, matches, and attempts plan commit.
    clock.advance(30)
    mutated = False
    snapshot_after_external_change: dict[str, tuple[int, int, int, int, int]] = (
        _snapshot_tree(media_root)
    )

    def apply_external_mutation() -> None:
        nonlocal mutated, snapshot_after_external_change
        if mutated or mutation_kind is None:
            return
        mutated = True
        if mutation_kind == "mutate_first_member":
            with video.open("ab") as fh:
                fh.write(b"-mutated-in-place")
        elif mutation_kind == "add_companion_subtitle":
            (incoming / "Amber Horizon (2001).es.srt").write_bytes(b"new-es-subtitle")
        elif mutation_kind == "add_two_competing_videos":
            (incoming / "Amber Horizon (2001).mkv").write_bytes(b"video-mkv")
            (incoming / "Amber Horizon (2001).mp4").write_bytes(b"video-mp4")
        elif mutation_kind == "add_claiming_video":
            (incoming / "Amber Horizon (2001).mkv").write_bytes(b"claiming-video")
        elif mutation_kind == "add_competing_video":
            (incoming / "Amber Horizon (2001).mp4").write_bytes(b"competing-mp4")
        elif mutation_kind == "add_competing_video_and_subtitle":
            (incoming / "Amber Horizon (2001).mp4").write_bytes(b"competing-mp4")
            (incoming / "Amber Horizon (2001).es.srt").write_bytes(b"contested-es-sub")
        elif mutation_kind == "remove_companion_subtitle":
            sub.unlink()
        elif mutation_kind == "replace_companion_subtitle":
            replacement = tmp_path / "replacement_sub.srt"
            replacement.write_bytes(b"replaced-subtitle-inode")
            os.replace(replacement, sub)
        elif mutation_kind == "remove_primary_video":
            video.unlink()
        elif mutation_kind == "replace_primary_video":
            replacement = tmp_path / "replacement_video.mkv"
            replacement.write_bytes(b"replaced-video-inode")
            os.replace(replacement, video)
        else:
            raise AssertionError(f"Unexpected mutation_kind: {mutation_kind}")
        snapshot_after_external_change = _snapshot_tree(media_root)

    def on_hash_chunk(rel: str, _chunk: int) -> None:
        if (
            hook_stage == "hash_second_member"
            and rel == "incoming/Amber Horizon (2001).srt"
        ):
            apply_external_mutation()

    class _HookJellyfin(_StubJellyfin):
        def search_movies(
            self, config: MediaConfig, *, title: str, year: int
        ) -> JellyfinSearchResult:
            res = super().search_movies(config, title=title, year=year)
            if hook_stage == "provider_lookup":
                apply_external_mutation()
            return res

    jf = _HookJellyfin(responses)
    s2 = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=lambda _c: guard,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
        on_hash_chunk=on_hash_chunk if hook_stage == "hash_second_member" else None,
    )

    # C1 itself never mutates the filesystem beyond the external mutation applied by the hook.
    assert _snapshot_tree(media_root) == snapshot_after_external_change
    if mutation_kind is not None:
        assert mutated is True
    assert len(jf.calls) == expected_jf_calls
    assert s2.planned_imports == expected_planned_imports
    assert s2.planned_reviews == expected_planned_reviews
    assert s2.observing == expected_observing
    assert s2.conflicts == expected_conflicts

    cand = storage.get_candidate(cid, database=db_path)
    assert cand.state == expected_state
    assert tuple(f.current_relpath for f in cand.files) == expected_member_relpaths

    if expected_state == "queued":
        plan = storage.get_import_plan(cid, database=db_path)
        assert plan is not None
        assert plan.phase == "planned"
        assert all(f.sha256 is not None for f in cand.files)
    elif expected_state == "observing":
        assert storage.get_import_plan(cid, database=db_path) is None
        assert cand.review_reason is None
        assert cand.stable_since == "2026-06-01T12:00:30.000000Z"
        assert all(f.sha256 is None for f in cand.files)
        if mutation_kind == "replace_companion_subtitle":
            recorded_sub = next(
                f
                for f in cand.files
                if f.current_relpath == "incoming/Amber Horizon (2001).srt"
            )
            assert recorded_sub.source_ino != orig_sub_ino
            assert recorded_sub.source_ino == os.lstat(sub).st_ino
    elif expected_state == "conflict":
        assert storage.get_import_plan(cid, database=db_path) is None
        assert cand.review_reason == "source_changed"
    else:
        raise AssertionError(f"Unexpected expected_state: {expected_state}")


def test_reconcile_summary_log_gate_covers_skipped_and_transitions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from nm_svc_media import reconciler

    _, db_path, ready_cfg, ready_guard = _setup_env(tmp_path, stable_seconds=60)
    unmounted_cfg = load_config({ENV_MEDIA_ROOT: str(tmp_path / "unmounted" / "media")})
    jf = _StubJellyfin({})

    monkeypatch.setattr(reconciler, "_last_reconcile_state", None)
    monkeypatch.setattr(reconciler, "_last_summary_logged_at", None)
    monotonic_now = 1000.0
    monkeypatch.setattr(reconciler.time, "monotonic", lambda: monotonic_now)

    def summary_lines() -> list[str]:
        return [
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith("media reconcile: ")
        ]

    def run(*, ready: bool) -> reconciler.ReconcileSummary:
        nonlocal monotonic_now
        monotonic_now += 60.0
        caplog.clear()
        if ready:
            return reconcile_once(
                config_loader=lambda: ready_cfg,
                mount_guard_factory=lambda _c: ready_guard,
                jellyfin_client=jf,
                database=db_path,
            )
        return reconcile_once(
            config_loader=lambda: unmounted_cfg,
            mount_guard_factory=MountGuard,
            jellyfin_client=jf,
            database=db_path,
        )

    with caplog.at_level(logging.INFO, logger="nm_core.media"):
        # First run (skipped): summary must be logged.
        s1 = run(ready=False)
        assert s1.skipped_reason is not None
        assert len(summary_lines()) == 1

        # Skipped -> ready before heartbeat: state change logs summary.
        s2 = run(ready=True)
        assert s2.skipped_reason is None
        assert len(summary_lines()) == 1

        # Repeated idle ready run before heartbeat: summary suppressed.
        s3 = run(ready=True)
        assert s3.skipped_reason is None
        assert summary_lines() == []

        # Ready -> skipped before heartbeat: state change logs summary.
        s4 = run(ready=False)
        assert s4.skipped_reason is not None
        assert len(summary_lines()) == 1

        # Skipped -> ready before heartbeat: recovery logs summary.
        s5 = run(ready=True)
        assert s5.skipped_reason is None
        assert len(summary_lines()) == 1

        # Repeated idle ready run after recovery: summary suppressed.
        s6 = run(ready=True)
        assert s6.skipped_reason is None
        assert summary_lines() == []
