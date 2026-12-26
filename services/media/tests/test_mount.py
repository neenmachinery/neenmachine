"""Focused tests for MountGuard, diskutil plist variants, and media-init layout safety."""

from __future__ import annotations

import errno
import os
import plistlib
import subprocess
from pathlib import Path

import pytest
from nm_svc_media.config import (
    ENV_MEDIA_ROOT,
    ENV_MEDIA_VOLUME_UUID,
    load_config,
)
from nm_svc_media.mount import (
    LAYOUT_DIRS,
    BootVolumeFacts,
    MountGuard,
    read_diskutil_plist,
)

TEST_UUID = "11111111-2222-4333-8444-555555555555"
OTHER_UUID = "99999999-8888-4777-8666-555555555555"
BOOT_GROUP_ID = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"


def _make_volume_env(tmp_path: Path) -> tuple[Path, Path]:
    mount_point = (tmp_path / "ext_vol").resolve()
    mount_point.mkdir()
    media_root = mount_point / "media"
    return mount_point, media_root


def _valid_plist(mount_point: Path, *, uuid: str = TEST_UUID, **overrides) -> dict:
    payload: dict = {
        "MountPoint": str(mount_point),
        "VolumeUUID": uuid,
        "Bootable": False,
        "SystemImage": False,
        "OSInternalMedia": False,
        "Locked": False,
        "WritableVolume": True,
        "APFSVolumeGroupID": "12345678-1234-4123-8123-1234567890AB",
    }
    payload.update(overrides)
    return payload


def _non_boot_facts(mount_point: Path) -> BootVolumeFacts:
    # Ensure test mount_point st_dev is distinct from simulated boot st_dev.
    mount_dev = os.lstat(mount_point).st_dev
    return BootVolumeFacts(
        boot_devs=frozenset({mount_dev + 999}),
        volume_group_id=BOOT_GROUP_ID,
    )


def _make_guard(
    media_root: Path,
    mount_point: Path,
    *,
    uuid: str | None = TEST_UUID,
    plist_data: dict | None = None,
    boot_facts: BootVolumeFacts | None = None,
    free_bytes: int | None = 500_000_000_000,
) -> MountGuard:
    env: dict[str, str] = {ENV_MEDIA_ROOT: str(media_root)}
    if uuid is not None:
        env[ENV_MEDIA_VOLUME_UUID] = uuid
    cfg = load_config(env)
    info = _valid_plist(mount_point) if plist_data is None else plist_data
    facts = _non_boot_facts(mount_point) if boot_facts is None else boot_facts
    return MountGuard(
        cfg,
        disk_info_reader=lambda _target: info,
        boot_facts_reader=lambda: facts,
        free_bytes_reader=lambda _fd: free_bytes,
        platform_name="darwin",
    )


def test_check_never_creates_missing_root(tmp_path: Path):
    mount_point, media_root = _make_volume_env(tmp_path)
    guard = _make_guard(media_root, mount_point)
    result = guard.check()
    assert not result.ok
    assert result.reason == "root_missing"
    assert not media_root.exists()


def test_check_requires_volume_uuid_before_touching_disk(tmp_path: Path):
    mount_point, media_root = _make_volume_env(tmp_path)
    called = False

    def fail_diskutil(_target: str):
        nonlocal called
        called = True
        return _valid_plist(mount_point)

    cfg = load_config({ENV_MEDIA_ROOT: str(media_root)})
    guard = MountGuard(
        cfg,
        disk_info_reader=fail_diskutil,
        boot_facts_reader=lambda: _non_boot_facts(mount_point),
        platform_name="darwin",
    )
    result = guard.check()
    assert not result.ok
    assert result.reason == "volume_uuid_missing"
    assert not called
    assert not media_root.exists()


def test_init_and_check_happy_path_idempotent_and_closes_fds(tmp_path: Path):
    mount_point, media_root = _make_volume_env(tmp_path)
    guard = _make_guard(media_root, mount_point, free_bytes=400_000_000_000)

    # verify-only fails before init and creates nothing.
    pre_verify = guard.init_layout(verify_only=True)
    assert not pre_verify.ok
    assert pre_verify.error_code == "root_missing"
    assert not media_root.exists()

    # First init creates root and 4 fixed directories.
    first = guard.init_layout(verify_only=False)
    assert first.ok
    assert first.action == "initialized"
    assert set(first.created_dirs) == {".", *LAYOUT_DIRS}
    for name in LAYOUT_DIRS:
        assert (media_root / name).is_dir()
    assert (os.lstat(media_root / ".staging").st_mode & 0o777) == 0o700

    # Place a synthetic fixture inside Movies/ and confirm idempotency + verify-only.
    (media_root / "Movies" / "Sample (2001)").mkdir()
    second = guard.init_layout(verify_only=False)
    assert second.ok
    assert second.action == "verified"
    assert second.created_dirs == ()

    verify_after = guard.init_layout(verify_only=True)
    assert verify_after.ok
    assert verify_after.action == "verified"

    # open_verified returns usable dir_fds and closes them cleanly.
    res, mount = guard.open_verified()
    assert res.ok
    assert res.layout_verified
    assert res.free_bytes == 400_000_000_000
    assert mount is not None
    opened_fds = [mount.root_fd, *mount.child_fds.values()]
    assert len(opened_fds) == 5
    mount.close()
    for fd in opened_fds:
        with pytest.raises(OSError) as exc:
            os.fstat(fd)
        assert exc.value.errno == errno.EBADF


@pytest.mark.parametrize(
    ("overrides", "expected_reason"),
    [
        ({"VolumeUUID": OTHER_UUID}, "volume_uuid_mismatch"),
        ({"VolumeUUID": ""}, "volume_uuid_unavailable"),
        ({"VolumeUUID": "not-a-uuid"}, "volume_uuid_unavailable"),
        ({"MountPoint": ""}, "volume_unmounted"),
        ({"MountPoint": None}, "volume_unmounted"),
        ({"Mounted": False}, "volume_unmounted"),
        ({"MountPoint": "/"}, "boot_volume"),
        ({"MountPoint": "/System/Volumes/Data"}, "boot_volume"),
        ({"SystemImage": True}, "boot_volume"),
        ({"OSInternalMedia": True}, "boot_volume"),
        ({"APFSVolumeGroupID": BOOT_GROUP_ID}, "boot_volume"),
        ({"Locked": True}, "volume_locked"),
        ({"WritableVolume": False}, "volume_read_only"),
        ({"Writable": False}, "volume_read_only"),
    ],
)
def test_diskutil_plist_variants_refused(
    tmp_path: Path, overrides: dict, expected_reason: str
):
    mount_point, media_root = _make_volume_env(tmp_path)
    media_root.mkdir()
    for name in LAYOUT_DIRS:
        (media_root / name).mkdir()

    guard = _make_guard(
        media_root,
        mount_point,
        plist_data=_valid_plist(mount_point, **overrides),
    )
    res = guard.check()
    assert not res.ok
    assert res.reason == expected_reason

    init_res = guard.init_layout(verify_only=False)
    assert not init_res.ok
    assert init_res.error_code == expected_reason


def test_refuses_boot_volume_by_st_dev(tmp_path: Path):
    mount_point, media_root = _make_volume_env(tmp_path)
    same_dev = os.lstat(mount_point).st_dev
    boot_facts = BootVolumeFacts(boot_devs=frozenset({same_dev}))
    guard = _make_guard(media_root, mount_point, boot_facts=boot_facts)

    init_res = guard.init_layout(verify_only=False)
    assert not init_res.ok
    assert init_res.error_code == "boot_volume"
    assert not media_root.exists()


def test_allows_external_distinct_device_with_bootable_flag(tmp_path: Path):
    mount_point, media_root = _make_volume_env(tmp_path)
    guard = _make_guard(
        media_root,
        mount_point,
        plist_data=_valid_plist(
            mount_point,
            Internal=False,
            OSInternalMedia=False,
            SystemImage=False,
            Bootable=True,
        ),
    )

    init_res = guard.init_layout(verify_only=False)
    assert init_res.ok
    assert init_res.action == "initialized"
    assert set(init_res.created_dirs) == {".", *LAYOUT_DIRS}

    verify_res = guard.init_layout(verify_only=True)
    assert verify_res.ok
    assert verify_res.action == "verified"

    check_res = guard.check()
    assert check_res.ok
    assert check_res.reason is None
    assert check_res.layout_verified


@pytest.mark.parametrize(
    "case",
    [
        "missing_root_init",
        "nested_missing_root_init",
        "existing_root_init",
        "existing_root_verify_only",
        "runtime_open_verified",
    ],
)
def test_mount_point_only_diskutil_probe_public_flows(tmp_path: Path, case: str):
    mount_point, media_root = _make_volume_env(tmp_path)
    if case == "nested_missing_root_init":
        nested_parent = mount_point / "nested"
        nested_parent.mkdir()
        media_root = nested_parent / "media"
    elif case in {
        "existing_root_init",
        "existing_root_verify_only",
        "runtime_open_verified",
    }:
        media_root.mkdir()
        for name in LAYOUT_DIRS:
            (media_root / name).mkdir()

    calls: list[str] = []

    def mount_point_only_reader(target: str) -> dict | None:
        calls.append(target)
        if target == str(mount_point):
            return _valid_plist(mount_point)
        return None

    cfg = load_config(
        {
            ENV_MEDIA_ROOT: str(media_root),
            ENV_MEDIA_VOLUME_UUID: TEST_UUID,
        }
    )
    guard = MountGuard(
        cfg,
        disk_info_reader=mount_point_only_reader,
        boot_facts_reader=lambda: _non_boot_facts(mount_point),
        free_bytes_reader=lambda _fd: 500_000_000_000,
        platform_name="darwin",
    )

    if case == "missing_root_init":
        res = guard.init_layout(verify_only=False)
        assert res.ok
        assert res.action == "initialized"
        assert res.error_code is None
        assert set(res.created_dirs) == {".", *LAYOUT_DIRS}
        assert calls == [str(mount_point), str(media_root), str(mount_point)]
    elif case == "nested_missing_root_init":
        res = guard.init_layout(verify_only=False)
        assert res.ok
        assert res.action == "initialized"
        assert res.error_code is None
        assert set(res.created_dirs) == {".", *LAYOUT_DIRS}
        assert calls == [
            str(media_root.parent),
            str(mount_point),
            str(media_root),
            str(media_root.parent),
            str(mount_point),
        ]
    elif case == "existing_root_init":
        res = guard.init_layout(verify_only=False)
        assert res.ok
        assert res.action == "verified"
        assert res.error_code is None
        assert res.created_dirs == ()
        assert calls == [
            str(media_root),
            str(mount_point),
            str(media_root),
            str(mount_point),
        ]
    elif case == "existing_root_verify_only":
        res = guard.init_layout(verify_only=True)
        assert res.ok
        assert res.action == "verified"
        assert res.error_code is None
        assert res.created_dirs == ()
        assert calls == [str(media_root), str(mount_point)]
    else:
        res, mount = guard.open_verified()
        assert res.ok
        assert res.reason is None
        assert res.layout_verified
        assert res.free_bytes == 500_000_000_000
        assert mount is not None
        assert calls == [str(media_root), str(mount_point)]
        opened_fds = [mount.root_fd, *mount.child_fds.values()]
        assert len(opened_fds) == 5
        mount.close()
        for fd in opened_fds:
            with pytest.raises(OSError) as exc:
                os.fstat(fd)
            assert exc.value.errno == errno.EBADF


def test_diskutil_probe_stops_at_device_boundary_and_preserves_unavailable(
    tmp_path: Path, monkeypatch
):
    mount_point, media_root = _make_volume_env(tmp_path)
    media_root.mkdir()
    for name in LAYOUT_DIRS:
        (media_root / name).mkdir()

    real_lstat = os.lstat
    mount_dev = real_lstat(mount_point).st_dev
    boot_dev = mount_dev + 999

    def fake_lstat(path, *args, **kwargs):
        st = real_lstat(path, *args, **kwargs)
        if kwargs.get("dir_fd") is None and str(path) == str(mount_point.parent):
            fields = list(st)
            fields[2] = boot_dev
            return os.stat_result(fields)
        return st

    monkeypatch.setattr(os, "lstat", fake_lstat)

    calls: list[str] = []

    def unavailable_on_volume_reader(target: str) -> dict | None:
        calls.append(target)
        if target == str(mount_point.parent) or target == "/":
            return _valid_plist(Path("/"), OSInternalMedia=True)
        return None

    cfg = load_config(
        {
            ENV_MEDIA_ROOT: str(media_root),
            ENV_MEDIA_VOLUME_UUID: TEST_UUID,
        }
    )
    guard = MountGuard(
        cfg,
        disk_info_reader=unavailable_on_volume_reader,
        boot_facts_reader=lambda: BootVolumeFacts(
            boot_devs=frozenset({boot_dev}),
            volume_group_id=BOOT_GROUP_ID,
        ),
        free_bytes_reader=lambda _fd: 500_000_000_000,
        platform_name="darwin",
    )

    res, mount = guard.open_verified()
    assert not res.ok
    assert res.reason == "diskutil_unavailable"
    assert mount is None
    assert calls == [str(media_root), str(mount_point)]


def test_refuses_root_outside_mount_point(tmp_path: Path):
    mount_point, media_root = _make_volume_env(tmp_path)
    other_mount = (tmp_path / "other_vol").resolve()
    other_mount.mkdir()
    guard = _make_guard(
        media_root,
        mount_point,
        plist_data=_valid_plist(other_mount),
    )
    init_res = guard.init_layout(verify_only=False)
    assert not init_res.ok
    assert init_res.error_code == "root_outside_mount"
    assert not media_root.exists()


def test_refuses_symlinks_in_parent_root_and_children(tmp_path: Path):
    mount_point, _ = _make_volume_env(tmp_path)
    real_target = (tmp_path / "real_target").resolve()
    real_target.mkdir()

    # 1. Symlink parent component.
    link_parent = mount_point / "linked_parent"
    link_parent.symlink_to(real_target)
    guard_parent = _make_guard(link_parent / "media", mount_point)
    assert guard_parent.init_layout().error_code == "root_symlink"
    assert not (real_target / "media").exists()

    # 2. Symlink at media_root.
    link_root = mount_point / "media_link"
    link_root.symlink_to(real_target)
    guard_root = _make_guard(link_root, mount_point)
    assert guard_root.init_layout().error_code == "root_symlink"
    assert guard_root.check().reason == "root_symlink"

    # 3. Symlink child directory.
    media_root = mount_point / "media_child_link"
    media_root.mkdir()
    for name in LAYOUT_DIRS:
        if name == "Movies":
            (media_root / name).symlink_to(real_target)
        else:
            (media_root / name).mkdir()
    guard_child = _make_guard(media_root, mount_point)
    assert guard_child.check().reason == "layout_symlink"
    assert guard_child.init_layout().error_code == "layout_symlink"


def test_refuses_populated_unknown_layout_without_mutating(tmp_path: Path):
    mount_point, media_root = _make_volume_env(tmp_path)
    media_root.mkdir()
    (media_root / "incoming").mkdir()
    (media_root / "unexpected_dir").mkdir()

    guard = _make_guard(media_root, mount_point)
    res = guard.init_layout(verify_only=False)
    assert not res.ok
    assert res.error_code == "populated_unknown_layout"
    # Must NOT have created missing layout directories after detecting unknown entry.
    assert not (media_root / "Movies").exists()
    assert not (media_root / ".staging").exists()
    assert not (media_root / "review").exists()


def test_refuses_missing_parent_without_mkdir_p(tmp_path: Path):
    mount_point, _ = _make_volume_env(tmp_path)
    deep_root = mount_point / "missing_parent" / "media"
    guard = _make_guard(deep_root, mount_point)
    res = guard.init_layout(verify_only=False)
    assert not res.ok
    assert res.error_code == "parent_missing"
    assert not (mount_point / "missing_parent").exists()


def test_refuses_split_device_child_directory(tmp_path: Path, monkeypatch):
    mount_point, media_root = _make_volume_env(tmp_path)
    media_root.mkdir()
    for name in LAYOUT_DIRS:
        (media_root / name).mkdir()

    guard = _make_guard(media_root, mount_point)
    real_lstat = os.lstat

    def fake_lstat(path, *args, **kwargs):
        st = real_lstat(path, *args, **kwargs)
        if path == "Movies" and kwargs.get("dir_fd") is not None:
            fields = list(st)
            fields[2] = st.st_dev + 42
            return os.stat_result(fields)
        return st

    monkeypatch.setattr(os, "lstat", fake_lstat)
    res = guard.check()
    assert not res.ok
    assert res.reason == "layout_device_mismatch"


def test_read_diskutil_plist_bounds_and_errors(monkeypatch):
    monkeypatch.setattr("nm_svc_media.mount.sys.platform", "darwin")

    valid_bytes = plistlib.dumps(
        {"MountPoint": "/Volumes/fake", "VolumeUUID": TEST_UUID}
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, valid_bytes, b""),
    )
    parsed = read_diskutil_plist("/Volumes/fake")
    assert parsed == {"MountPoint": "/Volumes/fake", "VolumeUUID": TEST_UUID}

    # Oversized output fails closed.
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0], 0, b"x" * (2 * 1024 * 1024 + 1), b""
        ),
    )
    assert read_diskutil_plist("/Volumes/fake") is None

    # Invalid plist fails closed.
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, b"not xml", b""),
    )
    assert read_diskutil_plist("/Volumes/fake") is None

    # Timeout fails closed.
    def raise_timeout(*a, **kw):
        raise subprocess.TimeoutExpired(a[0], 10)

    monkeypatch.setattr(subprocess, "run", raise_timeout)
    assert read_diskutil_plist("/Volumes/fake") is None

    # Non-darwin fails closed.
    monkeypatch.setattr("nm_svc_media.mount.sys.platform", "linux")
    assert read_diskutil_plist("/Volumes/fake") is None


def _layout(media_root: Path) -> None:
    for name in LAYOUT_DIRS:
        (media_root / name).mkdir(parents=True)


def _counting_guard(
    media_root: Path, mount_point: Path, infos: list[dict], calls: list[str]
) -> MountGuard:
    cfg = load_config(
        {ENV_MEDIA_ROOT: str(media_root), ENV_MEDIA_VOLUME_UUID: TEST_UUID}
    )
    facts = _non_boot_facts(mount_point)

    def reader(target: str) -> dict:
        calls.append(target)
        return infos[-1]

    return MountGuard(
        cfg,
        disk_info_reader=reader,
        boot_facts_reader=lambda: facts,
        free_bytes_reader=lambda _fd: 500_000_000_000,
        platform_name="darwin",
    )


def test_diskutil_reused_while_volume_identity_is_unchanged(tmp_path: Path):
    mount_point, media_root = _make_volume_env(tmp_path)
    _layout(media_root)
    calls: list[str] = []
    infos = [_valid_plist(mount_point)]
    guard = _counting_guard(media_root, mount_point, infos, calls)

    assert guard.check().ok
    assert len(calls) == 1
    # Same volume: no diskutil call, but every cheap check still runs.
    assert guard.check().ok
    assert len(calls) == 1, "diskutil ran again for an unchanged volume identity"
    (media_root / "review").rmdir()
    missing = guard.check()
    assert (missing.ok, missing.reason) == (False, "layout_missing")
    assert len(calls) == 1


def test_other_volume_at_same_mount_point_reruns_diskutil(tmp_path: Path):
    mount_point, media_root = _make_volume_env(tmp_path)
    _layout(media_root)
    calls: list[str] = []
    infos = [_valid_plist(mount_point)]
    guard = _counting_guard(media_root, mount_point, infos, calls)
    assert guard.check().ok
    assert guard.check().ok
    assert len(calls) == 1

    # Another drive mounted at the same path: new mount-point inode, other UUID.
    mount_point.rename(tmp_path / "old_vol")
    mount_point.mkdir()
    _layout(media_root)
    infos.append(_valid_plist(mount_point, uuid=OTHER_UUID))
    other = guard.check()
    assert (other.ok, other.reason) == (False, "volume_uuid_mismatch")
    assert len(calls) == 2
    # A failed validation is never cached: the next check asks diskutil again.
    assert not guard.check().ok
    assert len(calls) == 3


def test_read_only_remount_of_same_volume_reruns_diskutil(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    mount_point, media_root = _make_volume_env(tmp_path)
    _layout(media_root)
    calls: list[str] = []
    infos = [_valid_plist(mount_point)]
    guard = _counting_guard(media_root, mount_point, infos, calls)
    assert guard.check().ok
    assert len(calls) == 1

    # Same dev, inode, and birth time, but the volume is now mounted read-only.
    real_statvfs = os.statvfs

    class _ReadOnly:
        def __init__(self, st: os.statvfs_result) -> None:
            self._st = st
            self.f_flag = st.f_flag | os.ST_RDONLY

        def __getattr__(self, name: str):
            return getattr(self._st, name)

    monkeypatch.setattr(os, "statvfs", lambda p: _ReadOnly(real_statvfs(p)))
    infos.append(_valid_plist(mount_point, WritableVolume=False))
    ro = guard.check()
    assert (ro.ok, ro.reason) == (False, "volume_read_only")
    assert len(calls) == 2


def test_boot_facts_without_group_id_are_read_again(
    monkeypatch: pytest.MonkeyPatch,
):
    import nm_svc_media.mount as mount_mod

    results = [
        BootVolumeFacts(boot_devs=frozenset({1}), volume_group_id=None),
        BootVolumeFacts(boot_devs=frozenset({1}), volume_group_id=BOOT_GROUP_ID),
    ]
    reads: list[int] = []

    def fake_boot_facts() -> BootVolumeFacts:
        reads.append(1)
        return results[min(len(reads), len(results)) - 1]

    monkeypatch.setattr(mount_mod, "default_boot_facts", fake_boot_facts)
    monkeypatch.setattr(mount_mod, "sys", type("S", (), {"platform": "darwin"}))
    monkeypatch.setattr(mount_mod, "_boot_facts", None)
    assert mount_mod.process_boot_facts().volume_group_id is None
    assert mount_mod.process_boot_facts().volume_group_id == BOOT_GROUP_ID
    assert mount_mod.process_boot_facts().volume_group_id == BOOT_GROUP_ID
    assert len(reads) == 2


def test_default_guards_share_one_process_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import nm_svc_media.mount as mount_mod

    mount_point, media_root = _make_volume_env(tmp_path)
    _layout(media_root)
    calls: list[str] = []
    info = _valid_plist(mount_point)

    def fake_diskutil(target: str) -> dict:
        calls.append(target)
        return info

    boot_reads: list[int] = []

    def fake_boot_facts() -> BootVolumeFacts:
        boot_reads.append(1)
        return _non_boot_facts(mount_point)

    monkeypatch.setattr(mount_mod, "read_diskutil_plist", fake_diskutil)
    monkeypatch.setattr(mount_mod, "default_boot_facts", fake_boot_facts)
    monkeypatch.setattr(mount_mod, "sys", type("S", (), {"platform": "darwin"}))
    monkeypatch.setattr(mount_mod, "_boot_facts", None)
    mount_mod._PROCESS_VOLUME_CACHE.clear()
    cfg = load_config(
        {ENV_MEDIA_ROOT: str(media_root), ENV_MEDIA_VOLUME_UUID: TEST_UUID}
    )
    try:
        for _ in range(3):
            assert MountGuard(cfg, free_bytes_reader=lambda _fd: 10**12).check().ok
        # One boot-facts read and one diskutil volume probe for the whole process.
        assert boot_reads == [1]
        assert calls == [str(media_root)]
    finally:
        mount_mod._PROCESS_VOLUME_CACHE.clear()
