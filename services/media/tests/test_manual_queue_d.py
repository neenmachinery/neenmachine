"""Focused NM-292 slice D tests: manual review CAS queue, concurrency, HTTP 202, and C2 recovery."""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import sqlite3
import stat
import threading
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from nm_svc_media import restore_cli, storage
from nm_svc_media.app import create_app
from nm_svc_media.config import (
    ENV_JELLYFIN_API_KEY,
    ENV_JELLYFIN_API_ORIGIN,
    ENV_MEDIA_RESERVE_BYTES,
    ENV_MEDIA_ROOT,
    ENV_MEDIA_STABLE_SECONDS,
    ENV_MEDIA_VOLUME_UUID,
    ENV_MEDIA_WARNING_BYTES,
    MediaConfig,
    load_config,
)
from nm_svc_media.jellyfin import (
    JellyfinClient,
    JellyfinProbeResult,
    JellyfinSearchResult,
)
from nm_svc_media.matching import build_library_target
from nm_svc_media.model import (
    CandidateFileInput,
    CandidateRecord,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from nm_svc_media.mount import BootVolumeFacts, MountGuard
from nm_svc_media.reconciler import reconcile_once as _reconcile_once

reconcile_once = partial(_reconcile_once, deliver_outboxes=False)

TEST_UUID = "11111111-2222-4333-8444-555555555555"
BOOT_GROUP_ID = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"
TEST_API_KEY = "test-d-secret-token-9999"
RESERVE_BYTES = 200_000_000_000
WARNING_BYTES = 100_000_000_000


class _SimulatedCrash(RuntimeError):
    """Deterministic process-crash simulation raised from a C2 transition hook."""


class _FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = (
            datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC) if start is None else start
        )

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: int) -> None:
        self.current += timedelta(seconds=seconds)


class _EmptyJellyfin(JellyfinClient):
    def search_movies(
        self, config: MediaConfig, *, title: str, year: int
    ) -> JellyfinSearchResult:
        del config, title, year
        return JellyfinSearchResult(ok=True, items=())


class _DynamicMountController:
    def __init__(
        self,
        media_root: Path,
        mount_point: Path,
        *,
        free_bytes: int | None = 500_000_000_000,
    ) -> None:
        self.media_root = media_root
        self.mount_point = mount_point
        self.free_bytes = free_bytes
        self.mount_dev = os.lstat(mount_point).st_dev
        self._boot_facts = BootVolumeFacts(
            boot_devs=frozenset({self.mount_dev + 999}),
            volume_group_id=BOOT_GROUP_ID,
        )

    def _disk_info(self, _target: str) -> dict[str, Any] | None:
        return {
            "MountPoint": str(self.mount_point),
            "VolumeUUID": TEST_UUID,
            "Bootable": False,
            "SystemImage": False,
            "OSInternalMedia": False,
            "Locked": False,
            "WritableVolume": True,
            "APFSVolumeGroupID": "12345678-1234-4123-8123-1234567890AB",
        }

    def factory(self, cfg: MediaConfig) -> MountGuard:
        return MountGuard(
            cfg,
            disk_info_reader=self._disk_info,
            boot_facts_reader=lambda: self._boot_facts,
            free_bytes_reader=lambda _fd: self.free_bytes,
            platform_name="darwin",
        )


def _setup_env(
    tmp_path: Path,
    *,
    free_bytes: int = 500_000_000_000,
) -> tuple[Path, Path, MediaConfig, _DynamicMountController]:
    mount_point = (tmp_path / "ext_vol").resolve()
    mount_point.mkdir()
    media_root = mount_point / "media"
    db_path = tmp_path / "data" / "media.db"
    storage.initialize(db_path)

    cfg = load_config(
        {
            ENV_MEDIA_ROOT: str(media_root),
            ENV_MEDIA_VOLUME_UUID: TEST_UUID,
            ENV_MEDIA_RESERVE_BYTES: str(RESERVE_BYTES),
            ENV_MEDIA_WARNING_BYTES: str(WARNING_BYTES),
            ENV_MEDIA_STABLE_SECONDS: "30",
            ENV_JELLYFIN_API_ORIGIN: "http://127.0.0.1:8096",
            ENV_JELLYFIN_API_KEY: TEST_API_KEY,
        }
    )
    ctl = _DynamicMountController(media_root, mount_point, free_bytes=free_bytes)
    assert ctl.factory(cfg).init_layout().ok
    return media_root, db_path, cfg, ctl


def _install_no_unlink_no_copy_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbid(name: str):
        def _blocked(*_args, **_kwargs):
            raise AssertionError(f"Forbidden filesystem operation invoked: {name}")

        return _blocked

    monkeypatch.setattr(os, "unlink", _forbid("os.unlink"))
    monkeypatch.setattr(os, "remove", _forbid("os.remove"))
    monkeypatch.setattr(os, "link", _forbid("os.link"))
    monkeypatch.setattr(shutil, "copy", _forbid("shutil.copy"))
    monkeypatch.setattr(shutil, "copy2", _forbid("shutil.copy2"))
    monkeypatch.setattr(shutil, "copyfile", _forbid("shutil.copyfile"))
    monkeypatch.setattr(shutil, "move", _forbid("shutil.move"))


def _place_incoming_into_review(
    media_root: Path,
    db_path: Path,
    cfg: MediaConfig,
    ctl: _DynamicMountController,
    files: dict[str, bytes],
    *,
    clock: _FakeClock | None = None,
) -> tuple[CandidateRecord, dict[str, tuple[int, int, str]], _FakeClock]:
    """Drive C1 + C2 to place loose incoming files into `review/<candidate-id>/`."""
    clk = _FakeClock() if clock is None else clock
    facts: dict[str, tuple[int, int, str]] = {}
    for name, payload in files.items():
        path = media_root / "incoming" / name
        path.write_bytes(payload)
        st = os.lstat(path)
        facts[name] = (st.st_dev, st.st_ino, hashlib.sha256(payload).hexdigest())

    before_ids = {
        c.id
        for c in storage.list_active_candidates(location="review", database=db_path)
    }
    jf = _EmptyJellyfin()
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clk,
    )
    clk.advance(45)
    summary = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clk,
    )
    assert summary.review_placed == 1
    placed = [
        c
        for c in storage.list_active_candidates(location="review", database=db_path)
        if c.id not in before_ids
    ]
    assert len(placed) == 1
    assert placed[0].state == "review"
    assert placed[0].location == "review"
    return placed[0], facts, clk


def _seed_placed_review_candidate(
    db_path: Path,
    *,
    video_name: str = "mystery_clip.mkv",
    subtitle_names: tuple[str, ...] = ("mystery_clip.en.forced.srt",),
    ino_base: int = 1000,
    review_reason: str = "year_missing",
) -> CandidateRecord:
    """Create a durable DB-only placed review candidate via C1/C2 storage transitions."""
    files = [
        CandidateFileInput(
            kind="video",
            current_relpath=f"incoming/{video_name}",
            source_dev=10,
            source_ino=ino_base,
            size=4096,
            mtime_ns=1_700_000_000_000_000_000,
            sha256="a" * 64,
            capture_phase="source",
            source_relpath=f"incoming/{video_name}",
            dest_basename=video_name,
        )
    ]
    for idx, sub_name in enumerate(subtitle_names, start=1):
        files.append(
            CandidateFileInput(
                kind="subtitle",
                current_relpath=f"incoming/{sub_name}",
                source_dev=10,
                source_ino=ino_base + idx,
                size=512,
                mtime_ns=1_700_000_000_000_000_000,
                sha256=f"{idx:064x}",
                capture_phase="source",
                source_relpath=f"incoming/{sub_name}",
                dest_basename=sub_name,
            )
        )
    cand = storage.create_observed_candidate(
        source_relpath=f"incoming/{video_name}",
        files=files,
        database=db_path,
    )
    cand = storage.commit_review_placement_plan(
        cand.id,
        expected_version=cand.version,
        review_reason=review_reason,
        parsed_title="Mystery Clip",
        parsed_year=None,
        proposed_title="Mystery Clip",
        proposed_year=None,
        files=files,
        database=db_path,
    )
    return storage.commit_review_placed(
        cand.id,
        expected_version=cand.version,
        review_dir_relpath=f"review/{cand.id}",
        database=db_path,
    )


def _all_regular_files_under(root: Path) -> dict[int, tuple[str, bytes]]:
    found: dict[int, tuple[str, bytes]] = {}
    for cur, _dirs, filenames in os.walk(root, followlinks=False):
        for fname in filenames:
            full = Path(cur) / fname
            st = os.lstat(full)
            if stat.S_ISREG(st.st_mode):
                found[st.st_ino] = (
                    full.relative_to(root).as_posix(),
                    full.read_bytes(),
                )
    return found


def test_queue_review_import_reuses_c1_naming_and_rejects_invalid_inputs(
    tmp_path: Path,
):
    """Valid review candidate queues with C1-identical target names; bad inputs preserve review state."""
    db_path = tmp_path / "media.db"
    storage.initialize(db_path)

    cand = _seed_placed_review_candidate(
        db_path,
        video_name="draft_cut.mkv",
        subtitle_names=("draft_cut.en.forced.srt", "draft_cut.fr.vtt"),
    )
    before = storage.get_candidate(cand.id, database=db_path)

    # Invalid title, year, version, and candidate ID all raise typed ValidationError and mutate nothing.
    bad_cases: list[tuple[dict[str, Any], str]] = [
        ({"candidate_id": "not-hex32"}, "invalid_id"),
        ({"expected_version": 0}, "invalid_version"),
        ({"expected_version": -1}, "invalid_version"),
        ({"expected_version": True}, "invalid_version"),
        ({"title": ""}, "invalid_title"),
        ({"title": "   \t  "}, "invalid_title"),
        ({"title": "Bad/Title"}, "invalid_title"),
        ({"title": "Bad\\Title"}, "invalid_title"),
        ({"title": "."}, "invalid_title"),
        ({"title": ".."}, "invalid_title"),
        ({"title": ".hidden"}, "invalid_title"),
        ({"title": "Bad\x00Title"}, "invalid_title"),
        ({"title": "Bad\u200bTitle"}, "invalid_title"),
        ({"title": "bad\ud800title"}, "invalid_title"),
        ({"title": "bad\udffftitle"}, "invalid_title"),
        ({"title": "bad\udc00\ud800title"}, "invalid_title"),
        ({"title": "A" * 256}, "invalid_title"),
        ({"year": 1887}, "invalid_year"),
        ({"year": 2028}, "invalid_year"),
        ({"year": True}, "invalid_year"),
    ]
    for overrides, expected_code in bad_cases:
        params: dict[str, Any] = {
            "candidate_id": cand.id,
            "expected_version": cand.version,
            "title": "Sample Film",
            "year": 2020,
            "current_year": 2026,
            "database": db_path,
        }
        params.update(overrides)
        with pytest.raises(ValidationError) as exc:
            storage.queue_review_import(**params)
        assert exc.value.code == expected_code

    assert storage.get_candidate(cand.id, database=db_path) == before
    assert storage.get_import_plan(cand.id, database=db_path) is None

    # Valid Unicode NFD title with extra whitespace matches C1 `build_library_target` exactly.
    raw_title = "  Cafe\u0301   Noir  "
    expected_plan, err = build_library_target(
        title=raw_title,
        year=2027,  # current_year + 1 boundary allowed
        video_basename="draft_cut.mkv",
        subtitle_basenames=("draft_cut.en.forced.srt", "draft_cut.fr.vtt"),
        current_year=2026,
    )
    assert err is None and expected_plan is not None

    queued, plan = storage.queue_review_import(
        cand.id,
        expected_version=cand.version,
        title=raw_title,
        year=2027,
        current_year=2026,
        now="2026-06-01T12:10:00Z",
        database=db_path,
    )
    assert queued.state == "queued"
    assert queued.location == "review"
    assert queued.version == cand.version + 1
    assert queued.proposed_title == expected_plan.normalized_title
    assert queued.proposed_year == 2027
    assert queued.review_reason is None
    assert plan.candidate_id == cand.id
    assert plan.phase == "planned"
    assert plan.staging_relpath == f".staging/{cand.id}"
    assert plan.target_relpath == expected_plan.target_relpath
    assert plan.normalized_title == expected_plan.normalized_title
    assert plan.year == 2027
    assert plan.provider_kind == "manual"
    assert plan.provider_id is None

    # Every file stays at `review/<id>/...` with `capture_phase='source'` and C1-derived dest_basename.
    dest_by_rel = {
        f"review/{cand.id}/{m.source_basename}": m.dest_basename
        for m in expected_plan.members
    }
    assert {f.current_relpath for f in queued.files} == set(dest_by_rel.keys())
    for item in queued.files:
        assert item.source_relpath == item.current_relpath
        assert item.capture_phase == "source"
        assert item.is_active is True
        assert item.dest_basename == dest_by_rel[item.current_relpath]


def test_queue_review_import_rejects_missing_stale_non_review_duplicate_and_collisions(
    tmp_path: Path,
):
    """Typed 404/409 errors cover missing, stale, non-review, orphan, duplicate, and target collision."""
    db_path = tmp_path / "media.db"
    storage.initialize(db_path)

    # Missing candidate -> 404 candidate_not_found.
    with pytest.raises(NotFoundError) as nf:
        storage.queue_review_import(
            "a" * 32,
            expected_version=1,
            title="Missing Movie",
            year=2020,
            current_year=2026,
            database=db_path,
        )
    assert nf.value.code == "candidate_not_found"

    # Observing incoming candidate -> cannot queue.
    obs = storage.create_observed_candidate(
        source_relpath="incoming/obs.mkv",
        files=[
            CandidateFileInput(
                kind="video",
                current_relpath="incoming/obs.mkv",
                source_dev=1,
                source_ino=10,
                size=100,
                mtime_ns=100,
                sha256="b" * 64,
            )
        ],
        database=db_path,
    )
    with pytest.raises(ConflictError) as exc_obs:
        storage.queue_review_import(
            obs.id,
            expected_version=obs.version,
            title="Obs Movie",
            year=2020,
            current_year=2026,
            database=db_path,
        )
    assert exc_obs.value.code == "invalid_state_transition"

    # Pending review placement (`state=staging, location=incoming`) cannot bypass C2 placement.
    pending_review = storage.commit_review_placement_plan(
        obs.id,
        expected_version=obs.version,
        review_reason="year_missing",
        parsed_title="Obs",
        parsed_year=None,
        proposed_title="Obs",
        proposed_year=None,
        files=[
            CandidateFileInput(
                kind="video",
                current_relpath="incoming/obs.mkv",
                source_dev=1,
                source_ino=10,
                size=100,
                mtime_ns=100,
                sha256="b" * 64,
                capture_phase="source",
                source_relpath="incoming/obs.mkv",
                dest_basename="obs.mkv",
            )
        ],
        database=db_path,
    )
    with pytest.raises(ConflictError) as exc_bypass:
        storage.queue_review_import(
            pending_review.id,
            expected_version=pending_review.version,
            title="Obs Movie",
            year=2020,
            current_year=2026,
            database=db_path,
        )
    assert exc_bypass.value.code == "invalid_state_transition"
    assert storage.get_import_plan(pending_review.id, database=db_path) is None

    # Orphan subtitle placed in review -> candidate_not_importable, preserved untouched.
    sub_obs = storage.create_observed_candidate(
        source_relpath="incoming/orphan.srt",
        files=[
            CandidateFileInput(
                kind="subtitle",
                current_relpath="incoming/orphan.srt",
                source_dev=1,
                source_ino=11,
                size=50,
                mtime_ns=100,
                sha256="c" * 64,
                capture_phase="source",
                source_relpath="incoming/orphan.srt",
                dest_basename="orphan.srt",
            )
        ],
        database=db_path,
    )
    sub_plan = storage.commit_review_placement_plan(
        sub_obs.id,
        expected_version=sub_obs.version,
        review_reason="no_match",
        parsed_title=None,
        parsed_year=None,
        proposed_title=None,
        proposed_year=None,
        files=[
            CandidateFileInput(
                kind="subtitle",
                current_relpath="incoming/orphan.srt",
                source_dev=1,
                source_ino=11,
                size=50,
                mtime_ns=100,
                sha256="c" * 64,
                capture_phase="source",
                source_relpath="incoming/orphan.srt",
                dest_basename="orphan.srt",
            )
        ],
        database=db_path,
    )
    sub_placed = storage.commit_review_placed(
        sub_plan.id,
        expected_version=sub_plan.version,
        review_dir_relpath=f"review/{sub_plan.id}",
        database=db_path,
    )
    with pytest.raises(ConflictError) as exc_orphan:
        storage.queue_review_import(
            sub_placed.id,
            expected_version=sub_placed.version,
            title="Orphan Subtitle",
            year=2020,
            current_year=2026,
            database=db_path,
        )
    assert exc_orphan.value.code == "candidate_not_importable"
    assert storage.get_candidate(sub_placed.id, database=db_path) == sub_placed

    # Stale version, duplicate requests (both old and current versions), and case-insensitive target collision.
    c1 = _seed_placed_review_candidate(
        db_path, video_name="one.mkv", subtitle_names=(), ino_base=2000
    )
    c2 = _seed_placed_review_candidate(
        db_path, video_name="two.mkv", subtitle_names=(), ino_base=3000
    )

    with pytest.raises(ConflictError) as exc_stale:
        storage.queue_review_import(
            c1.id,
            expected_version=c1.version + 99,
            title="Northern Lights",
            year=2018,
            current_year=2026,
            database=db_path,
        )
    assert exc_stale.value.code == "version_conflict"
    assert storage.get_candidate(c1.id, database=db_path) == c1

    queued_c1, _ = storage.queue_review_import(
        c1.id,
        expected_version=c1.version,
        title="Northern Lights",
        year=2018,
        current_year=2026,
        database=db_path,
    )

    # Duplicate with old version -> version_conflict.
    with pytest.raises(ConflictError) as exc_dup_old:
        storage.queue_review_import(
            c1.id,
            expected_version=c1.version,
            title="Northern Lights",
            year=2018,
            current_year=2026,
            database=db_path,
        )
    assert exc_dup_old.value.code == "version_conflict"

    # Duplicate with updated version -> already_queued.
    with pytest.raises(ConflictError) as exc_dup_cur:
        storage.queue_review_import(
            c1.id,
            expected_version=queued_c1.version,
            title="Northern Lights",
            year=2018,
            current_year=2026,
            database=db_path,
        )
    assert exc_dup_cur.value.code == "already_queued"

    # Second candidate colliding on same target folder (case-insensitive) -> name_collision; c2 preserved!
    with pytest.raises(ConflictError) as exc_col:
        storage.queue_review_import(
            c2.id,
            expected_version=c2.version,
            title="northern lights",
            year=2018,
            current_year=2026,
            database=db_path,
        )
    assert exc_col.value.code == "name_collision"
    assert storage.get_candidate(c2.id, database=db_path) == c2
    assert storage.get_import_plan(c2.id, database=db_path) is None


def test_concurrent_queue_attempts_serialize_same_candidate_and_shared_target(
    tmp_path: Path,
):
    """Concurrent threads racing on one candidate or one target produce strictly one winner."""
    db_path = tmp_path / "media.db"
    storage.initialize(db_path)

    # Scenario 1: 6 threads race to queue the exact same review candidate.
    same_cand = _seed_placed_review_candidate(
        db_path, video_name="race_one.mkv", subtitle_names=(), ino_base=4000
    )
    workers = 6
    barrier1 = threading.Barrier(workers)
    outcomes1: list[str] = []
    errors1: list[BaseException] = []
    lock1 = threading.Lock()

    def _race_same(idx: int) -> None:
        try:
            barrier1.wait(timeout=10)
            try:
                storage.queue_review_import(
                    same_cand.id,
                    expected_version=same_cand.version,
                    title=f"Race Winner {idx}",
                    year=2021,
                    current_year=2026,
                    database=db_path,
                )
                tag = "ok"
            except ConflictError as exc:
                tag = exc.code
            with lock1:
                outcomes1.append(tag)
        except Exception as exc:  # noqa: BLE001 - capture worker failures and unblock siblings
            barrier1.abort()
            with lock1:
                errors1.append(exc)

    threads1 = [threading.Thread(target=_race_same, args=(i,)) for i in range(workers)]
    started1: list[threading.Thread] = []
    try:
        for t in threads1:
            t.start()
            started1.append(t)
    except BaseException:
        barrier1.abort()
        raise
    finally:
        for t in started1:
            t.join(timeout=10)
    assert not any(t.is_alive() for t in started1)
    assert not errors1

    assert outcomes1.count("ok") == 1
    assert outcomes1.count("version_conflict") == workers - 1
    final_same = storage.get_candidate(same_cand.id, database=db_path)
    assert final_same.state == "queued"
    assert final_same.version == same_cand.version + 1
    assert storage.get_import_plan(same_cand.id, database=db_path) is not None

    # Scenario 2: 5 different review candidates race for the exact same movie target (mixed case).
    cands = [
        _seed_placed_review_candidate(
            db_path,
            video_name=f"shared_{i}.mkv",
            subtitle_names=(),
            ino_base=5000 + i * 10,
        )
        for i in range(5)
    ]
    barrier2 = threading.Barrier(len(cands))
    outcomes2: list[tuple[str, str]] = []
    errors2: list[BaseException] = []
    lock2 = threading.Lock()

    def _race_target(cand: CandidateRecord, idx: int) -> None:
        try:
            barrier2.wait(timeout=10)
            title = "Shared Target" if idx % 2 == 0 else "shared target"
            try:
                storage.queue_review_import(
                    cand.id,
                    expected_version=cand.version,
                    title=title,
                    year=2022,
                    current_year=2026,
                    database=db_path,
                )
                tag = "ok"
            except ConflictError as exc:
                tag = exc.code
            with lock2:
                outcomes2.append((cand.id, tag))
        except Exception as exc:  # noqa: BLE001 - capture worker failures and unblock siblings
            barrier2.abort()
            with lock2:
                errors2.append(exc)

    threads2 = [
        threading.Thread(target=_race_target, args=(c, i)) for i, c in enumerate(cands)
    ]
    started2: list[threading.Thread] = []
    try:
        for t in threads2:
            t.start()
            started2.append(t)
    except BaseException:
        barrier2.abort()
        raise
    finally:
        for t in started2:
            t.join(timeout=10)
    assert not any(t.is_alive() for t in started2)
    assert not errors2

    winners = [cid for cid, tag in outcomes2 if tag == "ok"]
    losers = [cid for cid, tag in outcomes2 if tag == "name_collision"]
    assert len(winners) == 1
    assert len(losers) == len(cands) - 1
    for loser_id in losers:
        loser = storage.get_candidate(loser_id, database=db_path)
        assert loser.state == "review"
        assert loser.location == "review"
        assert storage.get_import_plan(loser_id, database=db_path) is None


def test_http_manual_import_route_202_no_fs_work_guards_and_privacy(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    """POST /media/api/candidates/{id}/import returns 202 + no-store with zero filesystem work."""
    db_path = tmp_path / "media.db"
    storage.initialize(db_path)
    cand = _seed_placed_review_candidate(
        db_path,
        video_name="http_film.mkv",
        subtitle_names=("http_film.en.srt",),
        ino_base=6000,
    )

    runtime_calls = {"config": 0, "mount": 0}

    def _cfg_loader() -> MediaConfig:
        runtime_calls["config"] += 1
        return load_config({})

    def _mount_checker(_cfg: MediaConfig):
        runtime_calls["mount"] += 1
        return MountGuard(_cfg).check()

    app = create_app(
        config_loader=_cfg_loader,
        mount_checker=_mount_checker,
        jellyfin_prober=lambda _c: JellyfinProbeResult(
            state="unconfigured", reason="jellyfin_api_key_missing"
        ),
        database=db_path,
        enable_scheduler=False,
    )

    with (
        caplog.at_level(logging.DEBUG, logger="nm_core.media"),
        TestClient(app) as client,
    ):
        # Reset counts after lifespan startup check.
        runtime_calls["config"] = 0
        runtime_calls["mount"] = 0

        # Forbidden / unimplemented routes must not exist.
        for method, path in (
            ("POST", "/media/api/reconcile"),
            ("GET", "/media/api/search"),
        ):
            r = client.request(method, path)
            assert r.status_code in (404, 405), (method, path, r.status_code)
            assert r.headers["cache-control"] == "no-store"

        # Cross-origin mutation rejected by RequestGuard with 403 + no-store.
        csrf = client.post(
            f"/media/api/candidates/{cand.id}/import",
            headers={"Origin": "https://evil.example.invalid"},
            json={
                "expected_version": cand.version,
                "title": "Blocked Origin",
                "year": 2020,
            },
        )
        assert csrf.status_code == 403
        assert csrf.headers["cache-control"] == "no-store"

        # Extra fields (arbitrary path / reserve bypass) and non-strict types rejected with 422.
        extra = client.post(
            f"/media/api/candidates/{cand.id}/import",
            json={
                "expected_version": cand.version,
                "title": "Extra Field",
                "year": 2020,
                "target_relpath": "/etc/passwd",
                "bypass_reserve": True,
            },
        )
        assert extra.status_code == 422
        assert extra.headers["cache-control"] == "no-store"
        assert extra.json()["code"] == "invalid_request"
        assert "/etc/passwd" not in extra.text

        # Secret canary in invalid title never leaks in error body or logs.
        bad_canary = "canary-secret-title-42/../../etc"
        bad_title = client.post(
            f"/media/api/candidates/{cand.id}/import",
            json={
                "expected_version": cand.version,
                "title": bad_canary,
                "year": 2020,
            },
        )
        assert bad_title.status_code == 422
        assert bad_title.headers["cache-control"] == "no-store"
        assert bad_title.json()["code"] == "invalid_title"
        assert bad_canary not in bad_title.text

        # Missing candidate -> 404.
        missing = client.post(
            f"/media/api/candidates/{'f' * 32}/import",
            json={"expected_version": 1, "title": "Valid Title", "year": 2020},
        )
        assert missing.status_code == 404
        assert missing.headers["cache-control"] == "no-store"
        assert missing.json()["code"] == "candidate_not_found"

        # Valid CAS queue -> HTTP 202, Cache-Control: no-store, location stays 'review'.
        secret_title = "Canary Private Movie"
        ok = client.post(
            f"/media/api/candidates/{cand.id}/import",
            json={
                "expected_version": cand.version,
                "title": secret_title,
                "year": 2019,
            },
        )
        assert ok.status_code == 202
        assert ok.headers["cache-control"] == "no-store"
        body = ok.json()
        assert body["status"] == "queued"
        assert body["id"] == cand.id
        assert body["state"] == "queued"
        assert body["location"] == "review"
        assert body["version"] == cand.version + 1
        assert body["proposed_title"] == secret_title
        assert body["proposed_year"] == 2019
        assert body["review_reason"] is None
        assert (
            body["target_relpath"]
            == "Movies/Canary Private Movie (2019)/Canary Private Movie (2019).mkv"
        )
        assert body["plan_phase"] == "planned"

        # Duplicate request -> 409 version_conflict; current-version retry -> 409 already_queued.
        dup_stale = client.post(
            f"/media/api/candidates/{cand.id}/import",
            json={
                "expected_version": cand.version,
                "title": secret_title,
                "year": 2019,
            },
        )
        assert dup_stale.status_code == 409
        assert dup_stale.headers["cache-control"] == "no-store"
        assert dup_stale.json()["code"] == "version_conflict"

        dup_cur = client.post(
            f"/media/api/candidates/{cand.id}/import",
            json={
                "expected_version": body["version"],
                "title": secret_title,
                "year": 2019,
            },
        )
        assert dup_cur.status_code == 409
        assert dup_cur.headers["cache-control"] == "no-store"
        assert dup_cur.json()["code"] == "already_queued"

        # Zero mount or config calls occurred during any POST request.
        assert runtime_calls == {"config": 0, "mount": 0}

    assert bad_canary not in caplog.text
    assert secret_title not in caplog.text
    assert cand.id not in caplog.text


def test_unpaired_surrogate_title_rejected_without_leaks_or_mutations(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    """Unpaired Unicode surrogates yield 422 invalid_title with no canary leak or DB/FS changes."""
    media_root, db_path, cfg, ctl = _setup_env(tmp_path)
    cand, _facts, _clock = _place_incoming_into_review(
        media_root,
        db_path,
        cfg,
        ctl,
        {"surrogate_case.mkv": b"synthetic-surrogate-video" * 32},
    )
    before_cand = storage.get_candidate(cand.id, database=db_path)
    before_files = _all_regular_files_under(media_root)
    canary = "canary-surrogate-secret-77"

    # Storage layer rejects unpaired surrogates via shared C1 validator with typed invalid_title.
    for bad_title in (
        f"{canary}\ud800title",
        f"{canary}\udffftitle",
        f"{canary}\udc00\ud800title",
    ):
        with pytest.raises(ValidationError) as exc:
            storage.queue_review_import(
                cand.id,
                expected_version=cand.version,
                title=bad_title,
                year=2020,
                current_year=2026,
                database=db_path,
            )
        assert exc.value.code == "invalid_title"
        assert canary not in exc.value.detail

    assert storage.get_candidate(cand.id, database=db_path) == before_cand
    assert storage.get_import_plan(cand.id, database=db_path) is None
    assert _all_regular_files_under(media_root) == before_files

    app = create_app(
        config_loader=lambda: cfg,
        mount_checker=lambda c: ctl.factory(c).check(),
        jellyfin_prober=lambda _c: JellyfinProbeResult(state="reachable", reason=None),
        database=db_path,
        enable_scheduler=False,
    )
    with (
        caplog.at_level(logging.DEBUG, logger="nm_core.media"),
        TestClient(app) as client,
    ):
        for raw_escape in (r"\ud800", r"\udfff", r"\udc00\ud800"):
            raw_body = (
                f'{{"expected_version": {cand.version}, '
                f'"title": "{canary}{raw_escape}title", "year": 2020}}'
            ).encode("ascii")
            resp = client.post(
                f"/media/api/candidates/{cand.id}/import",
                content=raw_body,
                headers={"Content-Type": "application/json"},
            )
            assert resp.status_code == 422
            assert resp.headers["cache-control"] == "no-store"
            assert resp.json()["code"] == "invalid_title"
            assert canary not in resp.text
            assert raw_escape not in resp.text

        assert storage.get_candidate(cand.id, database=db_path) == before_cand
        assert storage.get_import_plan(cand.id, database=db_path) is None
        assert _all_regular_files_under(media_root) == before_files

        # Valid Unicode (including NFD and supplementary-plane JSON surrogate pair -> U+1F3AC) stays accepted.
        valid_body = (
            f'{{"expected_version": {cand.version}, '
            r'"title": "Cafe\u0301 \ud83c\udfac Noir", "year": 2020}'
        ).encode("ascii")
        ok = client.post(
            f"/media/api/candidates/{cand.id}/import",
            content=valid_body,
            headers={"Content-Type": "application/json"},
        )
        assert ok.status_code == 202
        assert ok.headers["cache-control"] == "no-store"
        assert ok.json()["proposed_title"] == "Café \U0001f3ac Noir"

    assert canary not in caplog.text
    assert cand.id not in caplog.text


def test_manual_queue_end_to_end_c2_publish_same_basename_capacity_and_disk_collision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """C2 processes manually queued review plans with mount/capacity/collision/no-unlink rules."""
    _install_no_unlink_no_copy_guards(monkeypatch)
    media_root, db_path, cfg, ctl = _setup_env(tmp_path)

    # 1. Movie with subtitles placed in review -> HTTP 202 queue (zero disk move) -> capacity gate -> C2 publish.
    video_bytes = b"synthetic-review-movie-bytes-1" * 64
    sub_bytes = b"1\n00:00:01,000 --> 00:00:02,000\nHello\n"
    cand, facts, clock = _place_incoming_into_review(
        media_root,
        db_path,
        cfg,
        ctl,
        {"unmatched_cut.mkv": video_bytes, "unmatched_cut.en.forced.srt": sub_bytes},
    )

    app = create_app(
        config_loader=lambda: cfg,
        mount_checker=lambda c: ctl.factory(c).check(),
        jellyfin_prober=lambda _c: JellyfinProbeResult(state="reachable", reason=None),
        database=db_path,
        enable_scheduler=False,
    )
    with TestClient(app) as client:
        resp = client.post(
            f"/media/api/candidates/{cand.id}/import",
            json={
                "expected_version": cand.version,
                "title": "Amber Horizon",
                "year": 2016,
            },
        )
        assert resp.status_code == 202
        assert resp.headers["cache-control"] == "no-store"

    # Files MUST remain untouched in review/<id>/ until reconciler/C2 runs.
    assert (media_root / "review" / cand.id / "unmatched_cut.mkv").is_file()
    assert not (media_root / "Movies" / "Amber Horizon (2016)").exists()
    assert list((media_root / ".staging").iterdir()) == []

    # Drop below reserve before C2 capture -> blocked_space in location='review', zero disk changes.
    ctl.free_bytes = RESERVE_BYTES - 1
    clock.advance(60)
    s_blocked = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=_EmptyJellyfin(),
        database=db_path,
        now_fn=clock,
    )
    assert s_blocked.blocked_space == 1
    assert s_blocked.imported == 0
    blocked_cand = storage.get_candidate(cand.id, database=db_path)
    assert blocked_cand.state == "blocked_space"
    assert blocked_cand.location == "review"
    assert blocked_cand.review_reason == "space_reserve"
    assert (media_root / "review" / cand.id / "unmatched_cut.mkv").is_file()
    assert list((media_root / ".staging").iterdir()) == []

    # Space returns -> C2 moves review/<id> -> .staging/<id>/source -> ready -> Movies/Amber Horizon (2016).
    ctl.free_bytes = RESERVE_BYTES
    clock.advance(60)
    s_ok = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=_EmptyJellyfin(),
        database=db_path,
        now_fn=clock,
    )
    assert s_ok.imported == 1
    assert s_ok.conflicts == 0
    assert not (media_root / "review" / cand.id).exists()
    assert list((media_root / ".staging").iterdir()) == []

    pub_video = (
        media_root / "Movies" / "Amber Horizon (2016)" / "Amber Horizon (2016).mkv"
    )
    pub_sub = (
        media_root
        / "Movies"
        / "Amber Horizon (2016)"
        / "Amber Horizon (2016).en.forced.srt"
    )
    assert os.lstat(pub_video).st_ino == facts["unmatched_cut.mkv"][1]
    assert os.lstat(pub_sub).st_ino == facts["unmatched_cut.en.forced.srt"][1]
    assert pub_video.read_bytes() == video_bytes
    assert pub_sub.read_bytes() == sub_bytes

    imp = storage.get_import_by_candidate(cand.id, database=db_path)
    assert imp is not None
    assert imp.title == "Amber Horizon"
    assert imp.year == 2016
    outboxes = storage.list_delivery_outbox(imp.id, database=db_path)
    assert [o.kind for o in outboxes] == ["jellyfin_refresh", "timeline_post"]

    # 2. Same-basename case (`Solar Drift (2019).mkv` already matches final target basename).
    same_bytes = b"same-basename-bytes" * 32
    cand_same, facts_same, clock = _place_incoming_into_review(
        media_root,
        db_path,
        cfg,
        ctl,
        {"Solar Drift (2019).mkv": same_bytes},
        clock=clock,
    )
    storage.queue_review_import(
        cand_same.id,
        expected_version=cand_same.version,
        title="Solar Drift",
        year=2019,
        current_year=2026,
        database=db_path,
    )
    clock.advance(60)
    s_same = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=_EmptyJellyfin(),
        database=db_path,
        now_fn=clock,
    )
    assert s_same.imported == 1
    same_pub = media_root / "Movies" / "Solar Drift (2019)" / "Solar Drift (2019).mkv"
    assert os.lstat(same_pub).st_ino == facts_same["Solar Drift (2019).mkv"][1]

    # 3. On-disk target collision (untracked directory already in Movies/) preserves both trees untouched.
    preexisting_dir = media_root / "Movies" / "Existing Library Film (2015)"
    preexisting_dir.mkdir()
    sentinel = preexisting_dir / "keep.mkv"
    sentinel.write_bytes(b"existing-library-content")

    col_bytes = b"colliding-review-content" * 16
    cand_col, facts_col, clock = _place_incoming_into_review(
        media_root,
        db_path,
        cfg,
        ctl,
        {"unmatched_dup.mkv": col_bytes},
        clock=clock,
    )
    storage.queue_review_import(
        cand_col.id,
        expected_version=cand_col.version,
        title="Existing Library Film",
        year=2015,
        current_year=2026,
        database=db_path,
    )
    clock.advance(60)
    s_col = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=_EmptyJellyfin(),
        database=db_path,
        now_fn=clock,
    )
    assert s_col.conflicts == 1
    assert s_col.imported == 0
    col_after = storage.get_candidate(cand_col.id, database=db_path)
    assert col_after.state == "conflict"
    assert col_after.location == "review"
    assert col_after.review_reason == "name_collision"
    assert storage.get_import_plan(cand_col.id, database=db_path) is None
    assert sentinel.read_bytes() == b"existing-library-content"
    rev_file = media_root / "review" / cand_col.id / "unmatched_dup.mkv"
    assert os.lstat(rev_file).st_ino == facts_col["unmatched_dup.mkv"][1]
    assert rev_file.read_bytes() == col_bytes


def _restorable(db_path: Path) -> None:
    """Every record the media code writes, at any crash or failure boundary, passes
    the restore record checks (paths in the area their durable state names)."""
    with closing(sqlite3.connect(db_path)) as db:
        assert restore_cli.read_evidence(db).invalid == 0


@pytest.mark.parametrize(
    "crash_stage",
    [
        "before_create_staging",
        "after_create_staging",
        "before_capture_review_dir",
        "after_capture_review_dir",
        "after_capture_review_dir_commit",
        "after_create_ready_dir",
        "before_capture_member",
        "after_capture_member_rename",
        "after_capture_member_commit",
        "after_remove_staging_source",
        "after_capture_complete",
        "after_prepare",
        "before_publish_rename",
        "after_publish_rename",
        "after_verify_target",
        "before_remove_staging",
        "after_remove_staging",
        "before_db_final_commit",
    ],
)
def test_manual_queue_c2_crash_recovery_matrix_converges_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    crash_stage: str,
):
    """Crashing at every C2 review-import boundary converges cleanly on restart with zero data loss."""
    _install_no_unlink_no_copy_guards(monkeypatch)
    media_root, db_path, cfg, ctl = _setup_env(tmp_path)

    video_bytes = b"crash-matrix-video" * 64
    sub_bytes = b"1\n00:00:01,000 --> 00:00:02,000\nSub\n"
    cand, facts, clock = _place_incoming_into_review(
        media_root,
        db_path,
        cfg,
        ctl,
        {"mystery_cut.mkv": video_bytes, "mystery_cut.en.srt": sub_bytes},
    )
    storage.queue_review_import(
        cand.id,
        expected_version=cand.version,
        title="Recovery Harbor",
        year=2020,
        current_year=2026,
        database=db_path,
    )

    triggered = False

    def _crash_once(stage: str, candidate_id: str, _detail: str | None) -> None:
        nonlocal triggered
        if candidate_id == cand.id and stage == crash_stage and not triggered:
            triggered = True
            raise _SimulatedCrash(f"crash at {stage}")

    clock.advance(60)
    with pytest.raises(_SimulatedCrash):
        reconcile_once(
            config_loader=lambda: cfg,
            mount_guard_factory=ctl.factory,
            jellyfin_client=_EmptyJellyfin(),
            database=db_path,
            now_fn=clock,
            on_transition=_crash_once,
        )
    assert triggered
    _restorable(db_path)

    # All original file inodes and bytes still exist somewhere under the verified root right after crash.
    mid_files = _all_regular_files_under(media_root)
    assert facts["mystery_cut.mkv"][1] in mid_files
    assert facts["mystery_cut.en.srt"][1] in mid_files

    # Restarting reconcile_once converges deterministically to imported.
    clock.advance(60)
    summary = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=_EmptyJellyfin(),
        database=db_path,
        now_fn=clock,
    )
    assert summary.imported == 1
    assert summary.conflicts == 0
    assert not (media_root / "review" / cand.id).exists()
    _restorable(db_path)
    assert list((media_root / ".staging").iterdir()) == []

    final_files = _all_regular_files_under(media_root)
    assert final_files == {
        facts["mystery_cut.mkv"][1]: (
            "Movies/Recovery Harbor (2020)/Recovery Harbor (2020).mkv",
            video_bytes,
        ),
        facts["mystery_cut.en.srt"][1]: (
            "Movies/Recovery Harbor (2020)/Recovery Harbor (2020).en.srt",
            sub_bytes,
        ),
    }
    imp = storage.get_import_by_candidate(cand.id, database=db_path)
    assert imp is not None
    assert [o.kind for o in storage.list_delivery_outbox(imp.id, database=db_path)] == [
        "jellyfin_refresh",
        "timeline_post",
    ]
