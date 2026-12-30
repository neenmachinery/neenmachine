"""Comprehensive C2 staged same-volume move, capacity gate, and crash-recovery tests.

All end-to-end scenarios drive the public `reconcile_once()` entrypoint with default
automatic C2 plan execution, exercising real dir_fd operations, exclusive no-overwrite
renames (`RENAME_EXCL` / `RENAME_NOREPLACE`), fault injection, crash/cancellation
recovery at every transition boundary, and the invariant that no unlink or copy occurs
outside verified empty owned staging directories.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import logging
import os
import shutil
import sqlite3
import stat
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from nm_svc_media import restore_cli, storage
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
from nm_svc_media.fs import PosixMediaFilesystem
from nm_svc_media.jellyfin import (
    JellyfinClient,
    JellyfinMovieMatch,
    JellyfinSearchResult,
)
from nm_svc_media.model import (
    CandidateFileInput,
    ValidationError,
    import_staging_relpath,
    review_staging_relpath,
    review_target_relpath,
)
from nm_svc_media.mount import BootVolumeFacts, MountGuard, VerifiedMount
from nm_svc_media.reconciler import reconcile_once as _reconcile_once

# C2 isolation tests prove staged moves/recovery create pending outboxes without remote delivery.
reconcile_once = partial(_reconcile_once, deliver_outboxes=False)

TEST_UUID = "11111111-2222-4333-8444-555555555555"
BOOT_GROUP_ID = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"
TEST_API_KEY = "test-c2-secret-token-9999"
RESERVE_BYTES = 200_000_000_000
WARNING_BYTES = 100_000_000_000


class _SimulatedCrash(RuntimeError):
    """Deterministic process-crash simulation raised from a transition hook."""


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


class _DynamicMountController:
    """Controllable MountGuard provider supporting dynamic capacity and mount outages."""

    def __init__(
        self,
        media_root: Path,
        mount_point: Path,
        *,
        free_bytes: int | None = 500_000_000_000,
    ) -> None:
        self.media_root = media_root
        self.mount_point = mount_point
        self.free_bytes: int | None = free_bytes
        self.mounted = True
        self.wrong_uuid = False
        self.open_count = 0
        self.mount_dev = os.lstat(mount_point).st_dev
        self._boot_facts = BootVolumeFacts(
            boot_devs=frozenset({self.mount_dev + 999}),
            volume_group_id=BOOT_GROUP_ID,
        )

    def _disk_info(self, _target: str) -> dict[str, Any] | None:
        if not self.mounted:
            return None
        return {
            "MountPoint": str(self.mount_point),
            "VolumeUUID": (
                "99999999-8888-4777-8666-555555555555" if self.wrong_uuid else TEST_UUID
            ),
            "Bootable": False,
            "SystemImage": False,
            "OSInternalMedia": False,
            "Locked": False,
            "WritableVolume": True,
            "APFSVolumeGroupID": "12345678-1234-4123-8123-1234567890AB",
        }

    def _read_free(self, _fd: int) -> int | None:
        self.open_count += 1
        return self.free_bytes

    def factory(self, cfg: MediaConfig) -> MountGuard:
        return MountGuard(
            cfg,
            disk_info_reader=self._disk_info,
            boot_facts_reader=lambda: self._boot_facts,
            free_bytes_reader=self._read_free,
            platform_name="darwin",
        )


class _FaultInjectingFs(PosixMediaFilesystem):
    """Wraps `PosixMediaFilesystem` to record mutations and inject deterministic faults."""

    def __init__(
        self,
        *,
        on_mkdir: Callable[[int, str], None] | None = None,
        on_rename: Callable[[int, str, int, str], None] | None = None,
        on_rmdir: Callable[[str, str | None], None] | None = None,
        on_verify: Callable[[int, str], tuple[bool, str | None] | None] | None = None,
    ) -> None:
        self._on_mkdir = on_mkdir
        self._on_rename = on_rename
        self._on_rmdir = on_rmdir
        self._on_verify = on_verify
        self.mkdir_calls: list[str] = []
        self.rename_calls: list[tuple[str, str]] = []
        self.rmdir_calls: list[tuple[str, str | None]] = []

    def mkdir_exclusive(self, parent_fd: int, name: str, *, mode: int = 0o700) -> None:
        self.mkdir_calls.append(name)
        if self._on_mkdir is not None:
            self._on_mkdir(parent_fd, name)
        super().mkdir_exclusive(parent_fd, name, mode=mode)

    def rename_exclusive(
        self,
        src_dir_fd: int,
        src_name: str,
        dst_dir_fd: int,
        dst_name: str,
    ) -> None:
        self.rename_calls.append((src_name, dst_name))
        if self._on_rename is not None:
            self._on_rename(src_dir_fd, src_name, dst_dir_fd, dst_name)
        super().rename_exclusive(src_dir_fd, src_name, dst_dir_fd, dst_name)

    def rmdir_owned_staging(
        self,
        mount: VerifiedMount,
        staging_dir_name: str,
        *,
        sub_name: str | None = None,
    ) -> None:
        self.rmdir_calls.append((staging_dir_name, sub_name))
        if self._on_rmdir is not None:
            self._on_rmdir(staging_dir_name, sub_name)
        super().rmdir_owned_staging(mount, staging_dir_name, sub_name=sub_name)

    def verify_regular_file(
        self,
        dir_fd: int,
        name: str,
        *,
        expected_dev: int,
        expected_ino: int,
        expected_size: int,
        expected_mtime_ns: int,
        expected_sha256: str,
    ) -> tuple[bool, str | None]:
        if self._on_verify is not None:
            override = self._on_verify(dir_fd, name)
            if override is not None:
                return override
        return super().verify_regular_file(
            dir_fd,
            name,
            expected_dev=expected_dev,
            expected_ino=expected_ino,
            expected_size=expected_size,
            expected_mtime_ns=expected_mtime_ns,
            expected_sha256=expected_sha256,
        )


def _restorable(db_path: Path) -> None:
    """Every record the media code writes, at any crash or failure boundary, passes
    the restore record checks (paths in the area their durable state names)."""
    with closing(sqlite3.connect(db_path)) as db:
        assert restore_cli.read_evidence(db).invalid == 0


def _setup_c2_env(
    tmp_path: Path,
    *,
    stable_seconds: int = 30,
    free_bytes: int | None = 500_000_000_000,
    reserve_bytes: int = RESERVE_BYTES,
    warning_bytes: int = WARNING_BYTES,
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
            ENV_MEDIA_RESERVE_BYTES: str(reserve_bytes),
            ENV_MEDIA_WARNING_BYTES: str(warning_bytes),
            ENV_MEDIA_STABLE_SECONDS: str(stable_seconds),
            ENV_JELLYFIN_API_ORIGIN: "http://127.0.0.1:8096",
            ENV_JELLYFIN_API_KEY: TEST_API_KEY,
        }
    )
    ctl = _DynamicMountController(media_root, mount_point, free_bytes=free_bytes)
    assert ctl.factory(cfg).init_layout().ok
    return media_root, db_path, cfg, ctl


def _install_no_unlink_no_copy_guards(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fail immediately if `os.unlink`/`os.remove`/`os.link`/`shutil.copy*`/`shutil.move` run."""
    violations: list[str] = []

    def _forbid(name: str):
        def _blocked(*args, **kwargs):
            violations.append(f"{name}({args!r}, {kwargs!r})")
            raise AssertionError(f"Forbidden filesystem operation invoked: {name}")

        return _blocked

    monkeypatch.setattr(os, "unlink", _forbid("os.unlink"))
    monkeypatch.setattr(os, "remove", _forbid("os.remove"))
    monkeypatch.setattr(os, "link", _forbid("os.link"))
    monkeypatch.setattr(shutil, "copy", _forbid("shutil.copy"))
    monkeypatch.setattr(shutil, "copy2", _forbid("shutil.copy2"))
    monkeypatch.setattr(shutil, "copyfile", _forbid("shutil.copyfile"))
    monkeypatch.setattr(shutil, "move", _forbid("shutil.move"))
    return violations


def _write_incoming_files(
    media_root: Path, files: dict[str, bytes]
) -> dict[str, tuple[int, int, str]]:
    """Write files into `incoming/` and return `{name: (dev, ino, sha256)}`."""
    incoming = media_root / "incoming"
    facts: dict[str, tuple[int, int, str]] = {}
    for name, payload in files.items():
        path = incoming / name
        path.write_bytes(payload)
        st = os.lstat(path)
        facts[name] = (st.st_dev, st.st_ino, hashlib.sha256(payload).hexdigest())
    return facts


def _all_regular_files_under(root: Path) -> dict[int, tuple[str, bytes]]:
    """Map every regular file inode under `root` to `(relpath, bytes)`."""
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


def _seed_durable_plan_via_c1(
    media_root: Path,
    db_path: Path,
    cfg: MediaConfig,
    ctl: _DynamicMountController,
    *,
    files: dict[str, bytes],
    jf_responses: dict[tuple[str, int], JellyfinSearchResult],
) -> tuple[str, dict[str, tuple[int, int, str]], _FakeClock, _StubJellyfin]:
    """Drive C1 observation + stability + plan commit (without running C2 yet)."""
    facts = _write_incoming_files(media_root, files)
    clock = _FakeClock()
    jf = _StubJellyfin(jf_responses)
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
        execute_plans=False,
    )
    clock.advance(30)
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
        execute_plans=False,
    )
    active = storage.list_active_candidates(database=db_path)
    assert len(active) == 1
    return active[0].id, facts, clock, jf


def test_posix_fs_exclusive_rename_and_owned_staging_guards(tmp_path: Path):
    """Prove `rename_exclusive` refuses overwriting an empty dir and `rmdir_owned_staging` rejects non-owned names."""
    media_root, _db_path, cfg, ctl = _setup_c2_env(tmp_path)
    fs = PosixMediaFilesystem()
    result, mount = ctl.factory(cfg).open_verified()
    assert result.ok and mount is not None
    with mount:
        staging_fd = mount.child_fds[".staging"]
        movies_fd = mount.child_fds["Movies"]
        fs.mkdir_exclusive(staging_fd, "src_dir")
        fs.mkdir_exclusive(movies_fd, "Existing Empty (2001)")

        # Plain POSIX os.rename overwrites an empty dir; rename_exclusive MUST raise FileExistsError.
        with pytest.raises(FileExistsError):
            fs.rename_exclusive(
                staging_fd, "src_dir", movies_fd, "Existing Empty (2001)"
            )
        assert (media_root / ".staging" / "src_dir").is_dir()
        assert (media_root / "Movies" / "Existing Empty (2001)").is_dir()

        # Succeeds exclusively when target is absent.
        fs.rename_exclusive(staging_fd, "src_dir", movies_fd, "Fresh Target (2001)")
        assert not (media_root / ".staging" / "src_dir").exists()
        assert (media_root / "Movies" / "Fresh Target (2001)").is_dir()

        # rmdir_owned_staging strictly refuses non-owned names and unknown subdirs.
        for bad_name in (
            "incoming",
            "review",
            "Movies",
            "../incoming",
            "not-hex-id",
            "a" * 31,
        ):
            with pytest.raises(ValidationError):
                fs.rmdir_owned_staging(mount, bad_name)
        valid_id = "a" * 32
        with pytest.raises(ValidationError):
            fs.rmdir_owned_staging(mount, valid_id, sub_name="other")


def test_end_to_end_auto_import_and_review_placement_preserve_inodes_and_suffixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """Default `reconcile_once()` automatically executes both C1 import plans and review plans."""
    violations = _install_no_unlink_no_copy_guards(monkeypatch)
    media_root, db_path, cfg, ctl = _setup_c2_env(tmp_path, stable_seconds=30)

    movie_files = {
        "Amber.Horizon.2001.1080p.BluRay.mkv": b"amber-video-bytes",
        "Amber.Horizon.2001.1080p.BluRay.en.forced.SRT": b"en-forced-sub",
        "Amber.Horizon.2001.1080p.BluRay.pt-BR.sdh.vtt": b"pt-br-sub",
        "Amber.Horizon.2001.1080p.BluRay.srt": b"bare-sub",
    }
    review_files = {
        "Unmatched Mystery.mkv": b"unmatched-video",
        "Unmatched Mystery.en.srt": b"unmatched-sub",
    }
    movie_facts = _write_incoming_files(media_root, movie_files)
    review_facts = _write_incoming_files(media_root, review_files)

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
                        provider_id="4242",
                    ),
                ),
            )
        }
    )

    with caplog.at_level(logging.INFO, logger="nm_core.media"):
        # Scan 1: observe both groups without moving anything.
        s1 = reconcile_once(
            config_loader=lambda: cfg,
            mount_guard_factory=ctl.factory,
            jellyfin_client=jf,
            database=db_path,
            now_fn=clock,
        )
        assert s1.observing == 2
        assert s1.imported == 0
        assert s1.review_placed == 0

        # Scan 2 (after stable_seconds): C1 commits plans and C2 executes both automatically!
        clock.advance(30)
        s2 = reconcile_once(
            config_loader=lambda: cfg,
            mount_guard_factory=ctl.factory,
            jellyfin_client=jf,
            database=db_path,
            now_fn=clock,
        )
        assert s2.planned_imports == 1
        assert s2.planned_reviews == 1
        assert s2.imported == 1
        assert s2.review_placed == 1
        assert s2.conflicts == 0
        assert s2.blocked_space == 0

        # incoming/ and .staging/ are completely clean.
        assert list((media_root / "incoming").iterdir()) == []
        assert list((media_root / ".staging").iterdir()) == []

        # Movies/Amber Horizon (2001)/ has normalized names, safe subtitle suffixes, exact inodes & hashes!
        movie_dir = media_root / "Movies" / "Amber Horizon (2001)"
        expected_movie_map = {
            "Amber.Horizon.2001.1080p.BluRay.mkv": "Amber Horizon (2001).mkv",
            "Amber.Horizon.2001.1080p.BluRay.en.forced.SRT": "Amber Horizon (2001).en.forced.srt",
            "Amber.Horizon.2001.1080p.BluRay.pt-BR.sdh.vtt": "Amber Horizon (2001).pt-BR.sdh.vtt",
            "Amber.Horizon.2001.1080p.BluRay.srt": "Amber Horizon (2001).srt",
        }
        assert sorted(p.name for p in movie_dir.iterdir()) == sorted(
            expected_movie_map.values()
        )
        for src_name, dest_name in expected_movie_map.items():
            dest_path = movie_dir / dest_name
            st = os.lstat(dest_path)
            exp_dev, exp_ino, exp_sha = movie_facts[src_name]
            assert (st.st_dev, st.st_ino) == (exp_dev, exp_ino)
            assert hashlib.sha256(dest_path.read_bytes()).hexdigest() == exp_sha

        # Check durable DB state for imported movie + atomic 2 outboxes.
        all_cands = storage.status_summary(database=db_path)
        assert all_cands.candidate_counts["imported"] == 1
        assert all_cands.candidate_counts["review"] == 1
        assert all_cands.pending_deliveries == 2

        review_cands = storage.list_active_candidates(
            location="review", database=db_path
        )
        assert len(review_cands) == 1
        rev = review_cands[0]
        assert rev.state == "review"
        assert rev.location == "review"
        assert rev.review_reason == "year_missing"
        review_dir = media_root / "review" / rev.id
        assert sorted(p.name for p in review_dir.iterdir()) == sorted(
            review_files.keys()
        )
        for name in review_files:
            st = os.lstat(review_dir / name)
            exp_dev, exp_ino, exp_sha = review_facts[name]
            assert (st.st_dev, st.st_ino) == (exp_dev, exp_ino)
            assert (
                hashlib.sha256((review_dir / name).read_bytes()).hexdigest() == exp_sha
            )

        # Scan 3 (restart / steady state): idempotent, review verified, no duplicate moves or imports.
        clock.advance(60)
        s3 = reconcile_once(
            config_loader=lambda: cfg,
            mount_guard_factory=ctl.factory,
            jellyfin_client=jf,
            database=db_path,
            now_fn=clock,
        )
        assert s3.imported == 0
        assert s3.review_placed == 0
        assert s3.review_verified == 1
        assert s3.conflicts == 0

    assert violations == []
    for canary in (
        TEST_UUID,
        TEST_API_KEY,
        str(media_root),
        "Amber Horizon",
        "Unmatched Mystery",
    ):
        assert canary not in caplog.text


_COMMON_CRASH_BOUNDARIES = [
    ("before_create_staging", 1),
    ("after_create_staging", 1),
    ("after_create_ready_dir", 1),
    ("before_capture_member", 1),
    ("after_capture_member_rename", 1),
    ("after_capture_member_commit", 1),
    ("before_capture_member", 2),
    ("after_capture_member_rename", 2),
    ("after_capture_member_commit", 2),
    ("after_capture_complete", 1),
    ("before_publish_rename", 1),
    ("after_publish_rename", 1),
    ("after_verify_target", 1),
    ("before_remove_staging", 1),
    ("after_remove_staging", 1),
    ("before_db_final_commit", 1),
    ("after_db_final_commit", 1),
]
_CRASH_CASES = [
    ("import", stage, occ)
    for stage, occ in [*_COMMON_CRASH_BOUNDARIES, ("after_prepare", 1)]
] + [("review", stage, occ) for stage, occ in _COMMON_CRASH_BOUNDARIES]


@pytest.mark.parametrize(
    "exc_cls", [_SimulatedCrash, asyncio.CancelledError], ids=["crash", "cancel"]
)
@pytest.mark.parametrize(("plan_kind", "crash_stage", "occurrence"), _CRASH_CASES)
def test_crash_and_cancellation_recovery_matrix_converges_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    plan_kind: str,
    crash_stage: str,
    occurrence: int,
    exc_cls: type[BaseException],
):
    """Table-driven crash/cancellation at EVERY transition boundary converges on restart with zero loss."""

    violations = _install_no_unlink_no_copy_guards(monkeypatch)
    media_root, db_path, cfg, ctl = _setup_c2_env(tmp_path, stable_seconds=30)

    if plan_kind == "import":
        files = {
            "Glass.Harbor.2014.1080p.mkv": b"glass-harbor-video-payload",
            "Glass.Harbor.2014.1080p.en.srt": b"glass-harbor-sub-payload",
        }
        jf_responses = {
            ("Glass Harbor", 2014): JellyfinSearchResult(
                ok=True,
                items=(
                    JellyfinMovieMatch(
                        title="Glass Harbor",
                        year=2014,
                        provider_kind="tmdb",
                        provider_id="99",
                    ),
                ),
            )
        }
    else:
        files = {
            "Unknown Drift.mkv": b"unknown-drift-video-payload",
            "Unknown Drift.en.srt": b"unknown-drift-sub-payload",
        }
        jf_responses = {}

    cid, facts, clock, jf = _seed_durable_plan_via_c1(
        media_root, db_path, cfg, ctl, files=files, jf_responses=jf_responses
    )
    expected_inodes = {ino: (dev, sha) for dev, ino, sha in facts.values()}

    hits = 0

    def crash_hook(stage: str, cand_id: str, _detail: str | None) -> None:
        nonlocal hits
        if cand_id == cid and stage == crash_stage:
            hits += 1
            if hits == occurrence:
                raise exc_cls(f"injected {crash_stage}#{occurrence}")

    with pytest.raises(exc_cls):
        reconcile_once(
            config_loader=lambda: cfg,
            mount_guard_factory=ctl.factory,
            jellyfin_client=jf,
            database=db_path,
            now_fn=clock,
            on_transition=crash_hook,
        )
    assert hits == occurrence
    _restorable(db_path)

    # Zero data loss immediately after crash: every original inode & byte payload still exists!
    present_after_crash = _all_regular_files_under(media_root)
    assert set(present_after_crash.keys()) == set(expected_inodes.keys())
    for ino, (_rel, payload) in present_after_crash.items():
        assert hashlib.sha256(payload).hexdigest() == expected_inodes[ino][1]

    # Restart reconciler without fault injection -> must converge deterministically!
    clock.advance(60)
    s_recover = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    assert s_recover.conflicts == 0
    assert s_recover.blocked_space == 0
    _restorable(db_path)
    assert list((media_root / "incoming").iterdir()) == []
    assert list((media_root / ".staging").iterdir()) == []

    cand = storage.get_candidate(cid, database=db_path)
    if plan_kind == "import":
        assert cand.state == "imported"
        assert cand.location == "movies"
        plan = storage.get_import_plan(cid, database=db_path)
        assert plan is not None and plan.phase == "published"
        imp = storage.get_import_by_candidate(cid, database=db_path)
        assert imp is not None
        assert (
            imp.target_relpath == "Movies/Glass Harbor (2014)/Glass Harbor (2014).mkv"
        )
        outboxes = storage.list_delivery_outbox(imp.id, database=db_path)
        assert [o.kind for o in outboxes] == ["jellyfin_refresh", "timeline_post"]
        assert all(o.state == "pending" for o in outboxes)

        target_dir = media_root / "Movies" / "Glass Harbor (2014)"
        assert sorted(p.name for p in target_dir.iterdir()) == [
            "Glass Harbor (2014).en.srt",
            "Glass Harbor (2014).mkv",
        ]
        if crash_stage == "after_db_final_commit":
            assert s_recover.imported == 0
        else:
            assert s_recover.imported == 1
    else:
        assert cand.state == "review"
        assert cand.location == "review"
        assert cand.review_reason == "year_missing"
        target_dir = media_root / "review" / cid
        assert sorted(p.name for p in target_dir.iterdir()) == sorted(files.keys())
        if crash_stage == "after_db_final_commit":
            assert s_recover.review_placed == 0
            assert s_recover.review_verified == 1
        else:
            assert s_recover.review_placed == 1
            assert s_recover.review_verified == 1

    # Verify exact original inodes & SHA-256 at final destination.
    present_after_recover = _all_regular_files_under(media_root)
    assert set(present_after_recover.keys()) == set(expected_inodes.keys())
    for ino, (_rel, payload) in present_after_recover.items():
        assert hashlib.sha256(payload).hexdigest() == expected_inodes[ino][1]

    # Second restart: 100% idempotent, zero duplicate targets or rows.
    clock.advance(60)
    s_steady = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    assert s_steady.imported == 0
    assert s_steady.review_placed == 0
    assert s_steady.conflicts == 0
    assert violations == []


@pytest.mark.parametrize(
    ("fault_case", "expected_reason", "expected_location"),
    [
        ("mkdir_outer_eio", "move_failed", "incoming"),
        ("mkdir_outer_eexist", "source_changed", "staging"),
        ("mkdir_ready_eio", "move_failed", "staging"),
        ("capture_member1_exdev", "move_failed", "incoming"),
        ("capture_member1_eexist", "source_changed", "staging"),
        ("capture_member2_exdev", "move_failed", "staging"),
        ("publish_eexist", "name_collision", "staging"),
        ("publish_exdev", "move_failed", "staging"),
        ("publish_eio", "move_failed", "staging"),
        ("post_publish_verify_mismatch", "source_changed", "movies"),
        ("rmdir_staging_eio", "source_changed", "movies"),
    ],
)
def test_failure_at_each_publish_step_fails_closed_without_copy_or_unlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault_case: str,
    expected_reason: str,
    expected_location: str,
):
    """Table-driven OS fault injection at every staging/capture/publish/verify/cleanup step."""
    violations = _install_no_unlink_no_copy_guards(monkeypatch)
    media_root, db_path, cfg, ctl = _setup_c2_env(tmp_path, stable_seconds=30)

    files = {
        "Copper.Meridian.2012.mkv": b"copper-video",
        "Copper.Meridian.2012.en.srt": b"copper-sub",
    }
    jf_responses = {
        ("Copper Meridian", 2012): JellyfinSearchResult(
            ok=True,
            items=(JellyfinMovieMatch(title="Copper Meridian", year=2012),),
        )
    }
    cid, facts, clock, jf = _seed_durable_plan_via_c1(
        media_root, db_path, cfg, ctl, files=files, jf_responses=jf_responses
    )
    expected_inodes = {ino: sha for _dev, ino, sha in facts.values()}

    rename_count = 0
    publish_done = False

    def on_mkdir(_parent_fd: int, name: str) -> None:
        if fault_case == "mkdir_outer_eio" and name == cid:
            raise OSError(errno.EIO, "injected outer mkdir EIO")
        if fault_case == "mkdir_outer_eexist" and name == cid:
            raise FileExistsError(errno.EEXIST, "injected outer mkdir EEXIST")
        if fault_case == "mkdir_ready_eio" and name == "ready":
            raise OSError(errno.EIO, "injected ready mkdir EIO")

    def on_rename(_src_fd: int, src_name: str, _dst_fd: int, dst_name: str) -> None:
        nonlocal rename_count, publish_done
        rename_count += 1
        if fault_case == "capture_member1_exdev" and rename_count == 1:
            raise OSError(errno.EXDEV, "cross-device link")
        if fault_case == "capture_member1_eexist" and rename_count == 1:
            raise FileExistsError(errno.EEXIST, "staging file exists")
        if fault_case == "capture_member2_exdev" and rename_count == 2:
            raise OSError(errno.EXDEV, "cross-device link")
        if src_name == "ready" and dst_name == "Copper Meridian (2012)":
            if fault_case == "publish_eexist":
                raise FileExistsError(errno.EEXIST, "target exists")
            if fault_case == "publish_exdev":
                raise OSError(errno.EXDEV, "cross-device publish")
            if fault_case == "publish_eio":
                raise OSError(errno.EIO, "publish IO error")
            publish_done = True

    def on_verify(_dir_fd: int, _name: str) -> tuple[bool, str | None] | None:
        if fault_case == "post_publish_verify_mismatch" and publish_done:
            return False, "sha256_mismatch"
        return None

    def on_rmdir(_staging_name: str, sub_name: str | None) -> None:
        if fault_case == "rmdir_staging_eio" and sub_name is None:
            raise OSError(errno.EIO, "rmdir failed")

    fault_fs = _FaultInjectingFs(
        on_mkdir=on_mkdir,
        on_rename=on_rename,
        on_rmdir=on_rmdir,
        on_verify=on_verify,
    )

    summary = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        fs=fault_fs,
        database=db_path,
        now_fn=clock,
    )
    assert summary.imported == 0
    assert summary.conflicts >= 1

    cand = storage.get_candidate(cid, database=db_path)
    assert cand.state == "conflict"
    assert cand.review_reason == expected_reason
    assert cand.location == expected_location
    assert storage.get_import_by_candidate(cid, database=db_path) is None
    _restorable(db_path)

    # Every single original file inode and byte payload is preserved intact (zero data loss!).
    present = _all_regular_files_under(media_root)
    assert set(present.keys()) == set(expected_inodes.keys())
    for ino, (_rel, payload) in present.items():
        assert hashlib.sha256(payload).hexdigest() == expected_inodes[ino]

    # When post-publish verification fails, owned staging MUST NOT be removed!
    if fault_case == "post_publish_verify_mismatch":
        assert (media_root / ".staging" / cid).is_dir()
        assert fault_fs.rmdir_calls == []

    # When capture/publish fails before Movies rename, Movies/ remains completely empty!
    if fault_case not in ("post_publish_verify_mismatch", "rmdir_staging_eio"):
        assert list((media_root / "Movies").iterdir()) == []

    assert violations == []


@pytest.mark.parametrize(
    "collision_kind",
    ["empty_dir", "populated_dir", "regular_file", "symlink", "case_variant_dir"],
)
def test_target_collision_never_overwrites_or_merges_and_retains_staging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    collision_kind: str,
):
    """Exclusive no-overwrite publication fails closed against every target collision shape."""
    violations = _install_no_unlink_no_copy_guards(monkeypatch)
    media_root, db_path, cfg, ctl = _setup_c2_env(tmp_path, stable_seconds=30)

    files = {"Velvet.Compass.2018.mkv": b"new-incoming-movie"}
    jf_responses = {
        ("Velvet Compass", 2018): JellyfinSearchResult(
            ok=True,
            items=(JellyfinMovieMatch(title="Velvet Compass", year=2018),),
        )
    }
    cid, facts, clock, jf = _seed_durable_plan_via_c1(
        media_root, db_path, cfg, ctl, files=files, jf_responses=jf_responses
    )
    _, src_ino, src_sha = facts["Velvet.Compass.2018.mkv"]

    # Inject target collision RIGHT AFTER capture completes (before publish rename!),
    # proving staging is retained and Movies/ is never overwritten or merged.
    movies_dir = media_root / "Movies"
    existing_sentinel: Path | None = None
    collision_injected = False

    def create_collision_before_publish(
        stage: str, cand_id: str, _detail: str | None
    ) -> None:
        nonlocal collision_injected, existing_sentinel
        if cand_id != cid or stage != "after_prepare" or collision_injected:
            return
        collision_injected = True
        if collision_kind == "empty_dir":
            (movies_dir / "Velvet Compass (2018)").mkdir()
        elif collision_kind == "populated_dir":
            d = movies_dir / "Velvet Compass (2018)"
            d.mkdir()
            existing_sentinel = d / "existing.mkv"
            existing_sentinel.write_bytes(b"preexisting-library-bytes")
        elif collision_kind == "regular_file":
            existing_sentinel = movies_dir / "Velvet Compass (2018)"
            existing_sentinel.write_bytes(b"preexisting-file-bytes")
        elif collision_kind == "symlink":
            (movies_dir / "Velvet Compass (2018)").symlink_to(tmp_path)
        elif collision_kind == "case_variant_dir":
            d = movies_dir / "velvet compass (2018)"
            d.mkdir()
            existing_sentinel = d / "case-existing.mkv"
            existing_sentinel.write_bytes(b"case-variant-bytes")

    summary = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
        on_transition=create_collision_before_publish,
    )
    assert collision_injected is True
    assert summary.imported == 0
    assert summary.conflicts == 1

    cand = storage.get_candidate(cid, database=db_path)
    assert cand.state == "conflict"
    assert cand.location == "staging"
    assert cand.review_reason == "name_collision"
    assert storage.get_import_by_candidate(cid, database=db_path) is None

    # Captured file is safely retained in owned staging with original inode & SHA-256!
    staged_file = media_root / ".staging" / cid / "ready" / "Velvet Compass (2018).mkv"
    assert staged_file.is_file()
    assert os.lstat(staged_file).st_ino == src_ino
    assert hashlib.sha256(staged_file.read_bytes()).hexdigest() == src_sha

    # Pre-existing Movies entry is completely untouched (not overwritten, not merged).
    if existing_sentinel is not None:
        assert existing_sentinel.exists()
        assert existing_sentinel.read_bytes() != b"new-incoming-movie"
    if collision_kind == "symlink":
        assert (movies_dir / "Velvet Compass (2018)").is_symlink()
    if collision_kind == "empty_dir":
        assert list((movies_dir / "Velvet Compass (2018)").iterdir()) == []
    assert violations == []


def test_duplicate_input_routes_second_copy_to_review_without_touching_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Duplicate incoming inputs (same batch and post-import arrival) place safely in `review/`."""
    violations = _install_no_unlink_no_copy_guards(monkeypatch)
    media_root, db_path, cfg, ctl = _setup_c2_env(tmp_path, stable_seconds=30)

    _write_incoming_files(
        media_root,
        {
            "Northward.Signal.2020.mkv": b"first-copy-bytes",
            "Northward.Signal.2020.mp4": b"second-copy-bytes",
        },
    )
    clock = _FakeClock()
    jf = _StubJellyfin(
        {
            ("Northward Signal", 2020): JellyfinSearchResult(
                ok=True,
                items=(JellyfinMovieMatch(title="Northward Signal", year=2020),),
            )
        }
    )

    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    clock.advance(30)
    s2 = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    assert s2.imported == 1
    assert s2.review_placed == 1
    assert s2.conflicts == 0

    lib_file = (
        media_root
        / "Movies"
        / "Northward Signal (2020)"
        / "Northward Signal (2020).mkv"
    )
    assert lib_file.read_bytes() == b"first-copy-bytes"
    lib_ino = os.lstat(lib_file).st_ino

    rev_cands = storage.list_active_candidates(location="review", database=db_path)
    assert len(rev_cands) == 1
    assert rev_cands[0].review_reason == "name_collision"
    assert (
        media_root / "review" / rev_cands[0].id / "Northward.Signal.2020.mp4"
    ).read_bytes() == b"second-copy-bytes"

    # A third duplicate arrives LATER after import already completed -> also routed to review!
    _write_incoming_files(
        media_root, {"Northward.Signal.2020.m4v": b"third-copy-bytes"}
    )
    clock.advance(10)
    reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    clock.advance(30)
    s4 = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    assert s4.imported == 0
    assert s4.review_placed == 1
    assert os.lstat(lib_file).st_ino == lib_ino
    assert lib_file.read_bytes() == b"first-copy-bytes"
    assert len(storage.list_active_candidates(location="review", database=db_path)) == 2
    assert violations == []


@pytest.mark.parametrize(
    ("scenario", "plan_kind"),
    [
        ("replaced_before_capture", "import"),
        ("replaced_before_capture", "review"),
        ("same_size_mtime_content_swap_before_capture", "import"),
        ("partial_capture_member2_replaced", "import"),
        ("partial_capture_member2_replaced", "review"),
        ("partial_capture_member2_missing", "import"),
        ("partial_capture_member2_missing", "review"),
        ("open_fd_mutation_in_staging_before_publish", "import"),
        ("open_fd_mutation_in_staging_before_publish", "review"),
        ("unexpected_extra_file_in_staging", "import"),
    ],
)
def test_source_replacement_partial_capture_and_staging_mismatch_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    plan_kind: str,
):
    """Source changes before capture never touch incoming; post-capture mismatches retain staging."""
    violations = _install_no_unlink_no_copy_guards(monkeypatch)
    media_root, db_path, cfg, ctl = _setup_c2_env(tmp_path, stable_seconds=30)

    if plan_kind == "import":
        files = {
            "Silent.Lantern.2008.mkv": b"lantern-video-v1",
            "Silent.Lantern.2008.en.srt": b"lantern-sub-v1",
        }
        jf_responses = {
            ("Silent Lantern", 2008): JellyfinSearchResult(
                ok=True,
                items=(JellyfinMovieMatch(title="Silent Lantern", year=2008),),
            )
        }
    else:
        files = {
            "Silent.Lantern.mkv": b"lantern-video-v1",
            "Silent.Lantern.en.srt": b"lantern-sub-v1",
        }
        jf_responses = {}

    cid, facts, clock, jf = _seed_durable_plan_via_c1(
        media_root, db_path, cfg, ctl, files=files, jf_responses=jf_responses
    )
    incoming = media_root / "incoming"
    sorted_names = sorted(files.keys())
    member1_name, member2_name = sorted_names[0], sorted_names[1]
    staging_root = media_root / (
        import_staging_relpath(cid)
        if plan_kind == "import"
        else review_staging_relpath(cid)
    )
    member1_dest = (
        f"Silent Lantern (2008){Path(member1_name).suffix if member1_name.endswith('.mkv') else '.en.srt'}"
        if plan_kind == "import"
        else member1_name
    )

    replacement_ino: int | None = None
    hook: Callable[[str, str, str | None], None] | None = None

    if scenario == "replaced_before_capture":
        tmp_rep = tmp_path / "rep_m1"
        tmp_rep.write_bytes(b"brand-new-replacement")
        os.replace(tmp_rep, incoming / member1_name)
        replacement_ino = os.lstat(incoming / member1_name).st_ino
    elif scenario == "same_size_mtime_content_swap_before_capture":
        # Overwrite same byte length and restore exact original mtime_ns -> SHA-256 catches it!
        target_p = incoming / member1_name
        orig_st = os.lstat(target_p)
        target_p.write_bytes(b"X" * len(files[member1_name]))
        os.utime(target_p, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
        replacement_ino = os.lstat(target_p).st_ino
    elif scenario == "partial_capture_member2_replaced":

        def _replace_m2(stage: str, cand_id: str, _detail: str | None) -> None:
            nonlocal replacement_ino
            if (
                cand_id == cid
                and stage == "after_capture_member_commit"
                and replacement_ino is None
            ):
                tmp_rep = tmp_path / "rep_m2"
                tmp_rep.write_bytes(b"member2-replacement-bytes")
                os.replace(tmp_rep, incoming / member2_name)
                replacement_ino = os.lstat(incoming / member2_name).st_ino

        hook = _replace_m2
    elif scenario == "partial_capture_member2_missing":

        def _vanish_m2(stage: str, cand_id: str, _detail: str | None) -> None:
            if cand_id == cid and stage == "after_capture_member_commit":
                m2_path = incoming / member2_name
                if m2_path.exists():
                    # Move aside outside media_root without calling forbidden os.unlink.
                    os.replace(m2_path, tmp_path / "moved_away_m2")

        hook = _vanish_m2
    elif scenario == "open_fd_mutation_in_staging_before_publish":

        def _mutate_staged(stage: str, cand_id: str, _detail: str | None) -> None:
            if cand_id == cid and stage == "after_capture_complete":
                staged = staging_root / "ready" / member1_dest
                with staged.open("ab") as fh:
                    fh.write(b"-open-fd-mutation")

        hook = _mutate_staged
    elif scenario == "unexpected_extra_file_in_staging":

        def _drop_extra(stage: str, cand_id: str, _detail: str | None) -> None:
            if cand_id == cid and stage == "after_capture_complete":
                (staging_root / "ready" / "rogue.txt").write_bytes(b"unexpected")

        hook = _drop_extra

    summary = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
        on_transition=hook,
    )
    assert summary.imported == 0
    assert summary.review_placed == 0
    assert summary.conflicts >= 1

    cand = storage.get_candidate(cid, database=db_path)
    assert cand.state == "conflict"
    assert cand.review_reason == "source_changed"
    assert list((media_root / "Movies").iterdir()) == []
    assert list((media_root / "review").iterdir()) == []
    _restorable(db_path)

    if scenario in (
        "replaced_before_capture",
        "same_size_mtime_content_swap_before_capture",
    ):
        assert cand.location == "incoming"
        assert list((media_root / ".staging").iterdir()) == []
        assert os.lstat(incoming / member1_name).st_ino == replacement_ino
        if plan_kind == "import":
            # Unstarted import plan cancelled so replacement can claim the title later!
            assert storage.get_import_plan(cid, database=db_path) is None
    else:
        # Partial or post-capture conflict MUST retain owned staging untouched!
        assert cand.location == "staging"
        staged_m1 = staging_root / "ready" / member1_dest
        assert staged_m1.is_file()
        assert os.lstat(staged_m1).st_ino == facts[member1_name][1]
        if scenario == "partial_capture_member2_replaced":
            # Replacement in incoming/ was NOT touched, and C1 discovers it as a new candidate!
            assert os.lstat(incoming / member2_name).st_ino == replacement_ino
            active = storage.list_active_candidates(database=db_path)
            assert any(
                c.id != cid and c.source_relpath == f"incoming/{member2_name}"
                for c in active
            )

    assert violations == []


@pytest.mark.parametrize("plan_kind", ["import", "review"])
@pytest.mark.parametrize(
    "drop_point", ["before_capture", "between_members", "before_publish"]
)
def test_capacity_drop_blocks_without_mutation_and_recovers_when_space_returns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    plan_kind: str,
    drop_point: str,
):
    """Capacity below reserve produces `blocked_space` and no new rename, then converges once space returns."""
    violations = _install_no_unlink_no_copy_guards(monkeypatch)
    media_root, db_path, cfg, ctl = _setup_c2_env(
        tmp_path,
        stable_seconds=30,
        free_bytes=RESERVE_BYTES + WARNING_BYTES,
    )

    if plan_kind == "import":
        files = {
            "Orbit.Signal.2017.mkv": b"orbit-video",
            "Orbit.Signal.2017.en.srt": b"orbit-sub",
        }
        jf_responses = {
            ("Orbit Signal", 2017): JellyfinSearchResult(
                ok=True,
                items=(JellyfinMovieMatch(title="Orbit Signal", year=2017),),
            )
        }
    else:
        files = {
            "Orbit.Signal.mkv": b"orbit-video",
            "Orbit.Signal.en.srt": b"orbit-sub",
        }
        jf_responses = {}

    cid, facts, clock, jf = _seed_durable_plan_via_c1(
        media_root, db_path, cfg, ctl, files=files, jf_responses=jf_responses
    )

    hook: Callable[[str, str, str | None], None] | None = None
    if drop_point == "before_capture":
        ctl.free_bytes = RESERVE_BYTES - 1
    elif drop_point == "between_members":
        dropped = False

        def _drop_after_first(stage: str, cand_id: str, _detail: str | None) -> None:
            nonlocal dropped
            if (
                cand_id == cid
                and stage == "after_capture_member_commit"
                and not dropped
            ):
                dropped = True
                ctl.free_bytes = RESERVE_BYTES - 1

        hook = _drop_after_first
    elif drop_point == "before_publish":

        def _drop_before_pub(stage: str, cand_id: str, _detail: str | None) -> None:
            if cand_id == cid and stage == "after_capture_complete":
                ctl.free_bytes = RESERVE_BYTES - 1

        hook = _drop_before_pub

    s_blocked = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
        on_transition=hook,
    )
    assert s_blocked.blocked_space == 1
    assert s_blocked.imported == 0
    assert s_blocked.review_placed == 0
    assert s_blocked.conflicts == 0

    blocked_cand = storage.get_candidate(cid, database=db_path)
    assert blocked_cand.state == "blocked_space"
    if drop_point == "before_capture":
        assert blocked_cand.location == "incoming"
        assert list((media_root / ".staging").iterdir()) == []
        assert len(list((media_root / "incoming").iterdir())) == 2
    else:
        assert blocked_cand.location == "staging"
    assert list((media_root / "Movies").iterdir()) == []
    assert list((media_root / "review").iterdir()) == []

    if plan_kind == "import":
        assert blocked_cand.review_reason == "space_reserve"
    else:
        # Review plan MUST preserve its original C1 review reason while blocked!
        assert blocked_cand.review_reason == "year_missing"

    # Second blocked pass does NOT churn version or create conflicting C1 candidates for uncaptured members!
    v_before = blocked_cand.version
    clock.advance(60)
    s_still_blocked = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    assert s_still_blocked.blocked_space == 1
    assert s_still_blocked.conflicts == 0
    assert storage.get_candidate(cid, database=db_path).version == v_before

    # Space rises to EXACTLY reserve (`warning` band) -> importer resumes and completes cleanly!
    ctl.free_bytes = RESERVE_BYTES
    clock.advance(60)
    s_resumed = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    assert s_resumed.capacity_state == "warning"
    assert s_resumed.blocked_space == 0
    assert s_resumed.conflicts == 0
    assert list((media_root / "incoming").iterdir()) == []
    assert list((media_root / ".staging").iterdir()) == []

    final_cand = storage.get_candidate(cid, database=db_path)
    if plan_kind == "import":
        assert s_resumed.imported == 1
        assert final_cand.state == "imported"
        assert final_cand.location == "movies"
        assert final_cand.review_reason is None
    else:
        assert s_resumed.review_placed == 1
        assert final_cand.state == "review"
        assert final_cand.location == "review"
        assert final_cand.review_reason == "year_missing"

    # All original inodes preserved end-to-end.
    final_inodes = set(_all_regular_files_under(media_root).keys())
    assert final_inodes == {ino for _dev, ino, _sha in facts.values()}
    assert violations == []


def test_mount_revalidation_failure_mid_transition_halts_cleanly_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Mount identity loss before publish halts safely without mutation and converges when mount returns."""
    violations = _install_no_unlink_no_copy_guards(monkeypatch)
    media_root, db_path, cfg, ctl = _setup_c2_env(tmp_path, stable_seconds=30)

    files = {"Signal.Bridge.2019.mkv": b"bridge-video"}
    jf_responses = {
        ("Signal Bridge", 2019): JellyfinSearchResult(
            ok=True,
            items=(JellyfinMovieMatch(title="Signal Bridge", year=2019),),
        )
    }
    cid, facts, clock, jf = _seed_durable_plan_via_c1(
        media_root, db_path, cfg, ctl, files=files, jf_responses=jf_responses
    )

    def drop_mount_before_publish(
        stage: str, cand_id: str, _detail: str | None
    ) -> None:
        if cand_id == cid and stage == "after_prepare":
            ctl.wrong_uuid = True

    s_halted = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
        on_transition=drop_mount_before_publish,
    )
    assert s_halted.skipped_reason == "mount_blocked"
    assert s_halted.imported == 0
    assert list((media_root / "Movies").iterdir()) == []
    assert (
        media_root / ".staging" / cid / "ready" / "Signal Bridge (2019).mkv"
    ).is_file()

    # Restore verified mount -> restart converges cleanly!
    ctl.wrong_uuid = False
    clock.advance(60)
    s_done = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    assert s_done.skipped_reason is None
    assert s_done.imported == 1
    published = (
        media_root / "Movies" / "Signal Bridge (2019)" / "Signal Bridge (2019).mkv"
    )
    assert os.lstat(published).st_ino == facts["Signal.Bridge.2019.mkv"][1]
    assert list((media_root / ".staging").iterdir()) == []
    assert violations == []


@pytest.mark.parametrize(
    "bad_target_relpath",
    [
        "Movies/.hidden/Title (2001).mkv",
        "Movies/CON/CON.mkv",
        "Movies/Movies/Movies.mkv",
        "Movies/Title (2001)/NUL.mkv",
    ],
)
def test_reserved_target_names_in_durable_plan_fail_closed_to_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_target_relpath: str,
):
    """Reserved or unsafe target names never publish into `Movies/` and never touch `incoming/`."""
    violations = _install_no_unlink_no_copy_guards(monkeypatch)
    media_root, db_path, cfg, ctl = _setup_c2_env(tmp_path, stable_seconds=30)
    facts = _write_incoming_files(media_root, {"Sample (2001).mkv": b"sample-video"})
    dev, ino, sha = facts["Sample (2001).mkv"]
    st = os.lstat(media_root / "incoming" / "Sample (2001).mkv")

    cand = storage.create_observed_candidate(
        source_relpath="incoming/Sample (2001).mkv",
        files=[
            CandidateFileInput(
                kind="video",
                current_relpath="incoming/Sample (2001).mkv",
                source_dev=dev,
                source_ino=ino,
                size=st.st_size,
                mtime_ns=st.st_mtime_ns,
                sha256=sha,
                capture_phase="source",
                source_relpath="incoming/Sample (2001).mkv",
                dest_basename=Path(bad_target_relpath).name,
            )
        ],
        state="observing",
        location="incoming",
        database=db_path,
    )
    storage.commit_import_plan(
        cand.id,
        expected_version=cand.version,
        parsed_title="Sample",
        parsed_year=2001,
        normalized_title="Sample",
        year=2001,
        target_relpath=bad_target_relpath,
        provider_kind="tmdb",
        provider_id="1",
        files=[
            CandidateFileInput(
                kind="video",
                current_relpath="incoming/Sample (2001).mkv",
                source_dev=dev,
                source_ino=ino,
                size=st.st_size,
                mtime_ns=st.st_mtime_ns,
                sha256=sha,
                capture_phase="source",
                source_relpath="incoming/Sample (2001).mkv",
                dest_basename=Path(bad_target_relpath).name,
            )
        ],
        database=db_path,
    )

    summary = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=_StubJellyfin({}),
        database=db_path,
        now_fn=_FakeClock(),
    )
    assert summary.imported == 0
    assert summary.conflicts >= 1
    updated = storage.get_candidate(cand.id, database=db_path)
    assert updated.state == "conflict"
    assert updated.review_reason == "name_collision"
    assert list((media_root / "Movies").iterdir()) == []
    assert list((media_root / ".staging").iterdir()) == []
    assert (media_root / "incoming" / "Sample (2001).mkv").is_file()
    assert violations == []


def test_review_target_collision_retains_staging_and_never_overwrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Unexpected pre-existing `review/<candidate-id>` is never overwritten or merged."""
    violations = _install_no_unlink_no_copy_guards(monkeypatch)
    media_root, db_path, cfg, ctl = _setup_c2_env(tmp_path, stable_seconds=30)

    files = {"Ambiguous Film.mkv": b"ambiguous-bytes"}
    cid, facts, clock, jf = _seed_durable_plan_via_c1(
        media_root, db_path, cfg, ctl, files=files, jf_responses={}
    )
    existing_dir = media_root / review_target_relpath(cid)
    existing_dir.mkdir()
    existing_file = existing_dir / "other.mkv"
    existing_file.write_bytes(b"preexisting-review-bytes")

    summary = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    assert summary.review_placed == 0
    assert summary.conflicts == 1
    cand = storage.get_candidate(cid, database=db_path)
    assert cand.state == "conflict"
    assert cand.review_reason == "name_collision"
    assert existing_file.read_bytes() == b"preexisting-review-bytes"
    assert (
        os.lstat(media_root / "incoming" / "Ambiguous Film.mkv").st_ino
        == facts["Ambiguous Film.mkv"][1]
    )
    assert list((media_root / ".staging").iterdir()) == []
    assert violations == []


@pytest.mark.parametrize(
    "unexpected_kind",
    [
        "staging_symlink",
        "unexpected_outer_file",
        "captured_member_vanished",
        "cross_dev_plan",
    ],
)
def test_unexpected_staging_and_cross_device_plan_fail_closed_without_unlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unexpected_kind: str,
):
    """Unexpected staging artifacts, vanished captures, and cross-dev plans fail closed safely."""
    violations = _install_no_unlink_no_copy_guards(monkeypatch)
    media_root, db_path, cfg, ctl = _setup_c2_env(tmp_path, stable_seconds=30)

    files = {
        "Quartz.Harbor.2015.mkv": b"quartz-video",
        "Quartz.Harbor.2015.en.srt": b"quartz-sub",
    }
    jf_responses = {
        ("Quartz Harbor", 2015): JellyfinSearchResult(
            ok=True,
            items=(JellyfinMovieMatch(title="Quartz Harbor", year=2015),),
        )
    }
    cid, _facts, clock, jf = _seed_durable_plan_via_c1(
        media_root, db_path, cfg, ctl, files=files, jf_responses=jf_responses
    )

    if unexpected_kind == "staging_symlink":
        (media_root / ".staging" / cid).symlink_to(tmp_path)
    elif unexpected_kind == "unexpected_outer_file":
        outer = media_root / ".staging" / cid
        outer.mkdir()
        (outer / "stray.bin").write_bytes(b"stray")
    elif unexpected_kind == "captured_member_vanished":
        # Crash after member 1 commit, then move captured member 1 out of staging externally.
        def _crash_after_m1(stage: str, cand_id: str, _detail: str | None) -> None:
            if cand_id == cid and stage == "after_capture_member_commit":
                raise _SimulatedCrash("stop after member 1")

        with pytest.raises(_SimulatedCrash):
            reconcile_once(
                config_loader=lambda: cfg,
                mount_guard_factory=ctl.factory,
                jellyfin_client=jf,
                database=db_path,
                now_fn=clock,
                on_transition=_crash_after_m1,
            )
        staged_ready = media_root / ".staging" / cid / "ready"
        captured_files = list(staged_ready.iterdir())
        assert len(captured_files) == 1
        os.replace(captured_files[0], tmp_path / "vanished_member1")
    elif unexpected_kind == "cross_dev_plan":
        with storage._tx(db_path, write=True) as db:
            db.execute(
                "UPDATE candidate_files SET source_dev = source_dev + 1 WHERE candidate_id = ?",
                (cid,),
            )

    summary = reconcile_once(
        config_loader=lambda: cfg,
        mount_guard_factory=ctl.factory,
        jellyfin_client=jf,
        database=db_path,
        now_fn=clock,
    )
    assert summary.imported == 0
    assert summary.conflicts >= 1
    cand = storage.get_candidate(cid, database=db_path)
    assert cand.state == "conflict"
    if unexpected_kind == "cross_dev_plan":
        assert cand.review_reason == "move_failed"
        assert cand.location == "incoming"
    else:
        assert cand.review_reason == "source_changed"
        assert cand.location == "staging"
    assert list((media_root / "Movies").iterdir()) == []
    if unexpected_kind == "staging_symlink":
        assert (media_root / ".staging" / cid).is_symlink()
    if unexpected_kind == "unexpected_outer_file":
        assert (media_root / ".staging" / cid / "stray.bin").read_bytes() == b"stray"
    assert violations == []
