"""Focused table-matrix tests for C1 media discovery, subtitle grouping, and no-follow hashing."""

from __future__ import annotations

import hashlib
import os
import stat
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import pytest
from nm_svc_media.config import ENV_MEDIA_ROOT, ENV_MEDIA_VOLUME_UUID, load_config
from nm_svc_media.discovery import (
    SUBTITLE_EXTENSIONS,
    VIDEO_EXTENSIONS,
    Holds,
    classify_filename,
    hash_observed_file,
    scan_incoming,
    scan_review_directories,
)
from nm_svc_media.mount import BootVolumeFacts, MountGuard, VerifiedMount

TEST_UUID = "11111111-2222-4333-8444-555555555555"
BOOT_GROUP_ID = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"


def _make_verified_mount(tmp_path: Path) -> tuple[Path, VerifiedMount]:
    mount_point = (tmp_path / "ext_vol").resolve()
    mount_point.mkdir()
    media_root = mount_point / "media"
    env = {
        ENV_MEDIA_ROOT: str(media_root),
        ENV_MEDIA_VOLUME_UUID: TEST_UUID,
    }
    cfg = load_config(env)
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
    init_res = guard.init_layout()
    assert init_res.ok
    check_res, mount = guard.open_verified()
    assert check_res.ok and mount is not None
    return media_root, mount


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int, int, int, int]]:
    """Snapshot relative paths -> (mode, dev, ino, size, mtime_ns) without following symlinks."""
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


@pytest.mark.parametrize(
    ("filename", "expected_kind", "expected_ext"),
    [
        # Exact supported video extensions (case-insensitive).
        ("Amber Horizon (2001).mkv", "video", ".mkv"),
        ("Amber Horizon (2001).MKV", "video", ".mkv"),
        ("Amber Horizon (2001).mp4", "video", ".mp4"),
        ("Amber Horizon (2001).Mp4", "video", ".mp4"),
        ("Amber Horizon (2001).m4v", "video", ".m4v"),
        ("Amber Horizon (2001).M4V", "video", ".m4v"),
        ("Amber Horizon (2001).avi", "video", ".avi"),
        ("Amber Horizon (2001).AVI", "video", ".avi"),
        ("Amber Horizon (2001).mov", "video", ".mov"),
        ("Amber Horizon (2001).MOV", "video", ".mov"),
        # Exact supported subtitle extensions (case-insensitive).
        ("Amber Horizon (2001).srt", "subtitle", ".srt"),
        ("Amber Horizon (2001).SRT", "subtitle", ".srt"),
        ("Amber Horizon (2001).ass", "subtitle", ".ass"),
        ("Amber Horizon (2001).ssa", "subtitle", ".ssa"),
        ("Amber Horizon (2001).vtt", "subtitle", ".vtt"),
        ("Amber Horizon (2001).sub", "subtitle", ".sub"),
        ("Amber Horizon (2001).idx", "subtitle", ".idx"),
        ("Amber Horizon (2001).en.forced.VTT", "subtitle", ".vtt"),
        # Ignored / unsupported files.
        ("Amber Horizon (2001).webm", None, None),
        ("Amber Horizon (2001).wmv", None, None),
        ("Amber Horizon (2001).flv", None, None),
        ("Amber Horizon (2001).ts", None, None),
        ("Amber Horizon (2001).iso", None, None),
        ("Amber Horizon (2001).nfo", None, None),
        ("Amber Horizon (2001).txt", None, None),
        ("Amber Horizon (2001).jpg", None, None),
        ("Amber Horizon (2001).part", None, None),
        ("Amber Horizon (2001).mkv.part", None, None),
        ("no_extension", None, None),
        (".DS_Store", None, None),
        ("._Amber Horizon (2001).mkv", None, None),
        (".hidden.mkv", None, None),
        (".mkv", None, None),
        ("bad\nname.mkv", None, None),
    ],
)
def test_supported_and_ignored_filename_matrix(
    filename: str, expected_kind: str | None, expected_ext: str | None
):
    assert VIDEO_EXTENSIONS == frozenset({".mkv", ".mp4", ".m4v", ".avi", ".mov"})
    assert SUBTITLE_EXTENSIONS == frozenset(
        {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx"}
    )
    res = classify_filename(filename)
    if expected_kind is None:
        assert res is None
    else:
        assert res is not None
        kind, _stem, ext = res
        assert kind == expected_kind
        assert ext == expected_ext


def test_direct_only_and_no_links_or_special_files_in_incoming_and_review(
    tmp_path: Path,
):
    media_root, mount = _make_verified_mount(tmp_path)
    incoming = media_root / "incoming"
    review = media_root / "review"

    # Direct supported video in incoming.
    direct_video = incoming / "Amber Horizon (2001).mkv"
    direct_video.write_bytes(b"video-bytes")

    # Unsupported file in incoming.
    (incoming / "notes.txt").write_text("ignore me")

    # Nested subdirectory inside incoming (must NOT be recursed into).
    nested = incoming / "nested_folder"
    nested.mkdir()
    (nested / "Nested Signal (2002).mkv").write_bytes(b"nested-video")

    # Symlink to a real video file outside incoming (must NOT be followed).
    outside = tmp_path / "outside.mkv"
    outside.write_bytes(b"outside-video")
    os.symlink(outside, incoming / "Linked Signal (2003).mkv")

    # Broken symlink in incoming.
    os.symlink(tmp_path / "does_not_exist.mkv", incoming / "Broken Link (2004).mkv")

    # Special FIFO file in incoming (must NOT be opened or included).
    os.mkfifo(incoming / "Pipe Signal (2005).mkv")

    # Review directory cases:
    owned_id = "a" * 32
    unowned_id = "b" * 32
    symlink_id = "c" * 32

    # 1. Valid importer-owned review directory with direct file, nested dir, symlink, FIFO.
    owned_dir = review / owned_id
    owned_dir.mkdir()
    (owned_dir / "Glass Harbor.mkv").write_bytes(b"review-video")
    (owned_dir / "nested").mkdir()
    (owned_dir / "nested" / "Deep (2006).mkv").write_bytes(b"deep")
    os.symlink(outside, owned_dir / "Linked Review (2007).mkv")
    os.mkfifo(owned_dir / "Pipe Review (2008).mkv")

    # 2. Unowned 32-hex dir, arbitrary subdir, and loose file directly under review/.
    (review / unowned_id).mkdir()
    (review / unowned_id / "Unowned (2009).mkv").write_bytes(b"unowned")
    (review / "arbitrary_dir").mkdir()
    (review / "arbitrary_dir" / "Arbitrary (2010).mkv").write_bytes(b"arbitrary")
    (review / "Loose Review (2011).mkv").write_bytes(b"loose")

    # 3. Owned ID that was replaced by a symlink (must fail closed).
    os.symlink(outside.parent, review / symlink_id)

    before = _snapshot_tree(media_root)
    with mount:
        inc_scan = scan_incoming(mount, holds=Holds())
        assert len(inc_scan.groups) == 1
        assert inc_scan.groups[0].group_kind == "movie"
        assert inc_scan.groups[0].primary.relpath == "incoming/Amber Horizon (2001).mkv"
        assert inc_scan.ignored_count == 5  # txt, nested dir, 2 symlinks, FIFO

        rev_obs = scan_review_directories(mount, [owned_id, symlink_id, "d" * 32])
        assert set(rev_obs.keys()) == {owned_id, symlink_id, "d" * 32}
        assert rev_obs[owned_id].present is True
        assert [f.relpath for f in rev_obs[owned_id].files] == [
            f"review/{owned_id}/Glass Harbor.mkv"
        ]
        assert rev_obs[symlink_id].present is False
        assert rev_obs[symlink_id].error_code == "review_dir_invalid"
        assert rev_obs["d" * 32].present is False
        assert rev_obs["d" * 32].error_code == "review_dir_missing"

    assert _snapshot_tree(media_root) == before


@pytest.mark.parametrize(
    ("label", "files", "expected_groups"),
    [
        (
            "exact_and_prefix_subtitles",
            [
                "Amber Horizon (2001).mkv",
                "Amber Horizon (2001).srt",
                "Amber Horizon (2001).en.forced.srt",
                "Amber Horizon (2001).fr.vtt",
                "Amber Horizon (2001)2.srt",  # NOT stem. prefix -> orphan
                "Amber Horizon (2001)_en.srt",  # NOT stem. prefix -> orphan
            ],
            [
                (
                    "movie",
                    "incoming/Amber Horizon (2001).mkv",
                    [
                        "incoming/Amber Horizon (2001).en.forced.srt",
                        "incoming/Amber Horizon (2001).fr.vtt",
                        "incoming/Amber Horizon (2001).mkv",
                        "incoming/Amber Horizon (2001).srt",
                    ],
                    False,
                ),
                (
                    "orphan_subtitle",
                    "incoming/Amber Horizon (2001)2.srt",
                    ["incoming/Amber Horizon (2001)2.srt"],
                    False,
                ),
                (
                    "orphan_subtitle",
                    "incoming/Amber Horizon (2001)_en.srt",
                    ["incoming/Amber Horizon (2001)_en.srt"],
                    False,
                ),
            ],
        ),
        (
            "case_and_unicode_nfc_nfd_subtitle_pairing",
            [
                unicodedata.normalize("NFC", "Café Lumière (2011).mkv"),
                unicodedata.normalize("NFD", "café lumière (2011).EN.SRT"),
            ],
            [
                (
                    "movie",
                    "incoming/"
                    + unicodedata.normalize("NFC", "Café Lumière (2011).mkv"),
                    sorted(
                        [
                            "incoming/"
                            + unicodedata.normalize("NFC", "Café Lumière (2011).mkv"),
                            "incoming/"
                            + unicodedata.normalize(
                                "NFD", "café lumière (2011).EN.SRT"
                            ),
                        ]
                    ),
                    False,
                ),
            ],
        ),
        (
            "orphan_subtitle_alone",
            ["Stray Caption (2015).ass"],
            [
                (
                    "orphan_subtitle",
                    "incoming/Stray Caption (2015).ass",
                    ["incoming/Stray Caption (2015).ass"],
                    False,
                ),
            ],
        ),
        (
            "ambiguous_same_stem_two_videos",
            [
                "Silent Lantern (2008).mkv",
                "Silent Lantern (2008).mp4",
                "Silent Lantern (2008).en.srt",
            ],
            [
                (
                    "ambiguous_subtitle",
                    "incoming/Silent Lantern (2008).en.srt",
                    ["incoming/Silent Lantern (2008).en.srt"],
                    True,
                ),
                (
                    "movie",
                    "incoming/Silent Lantern (2008).mkv",
                    ["incoming/Silent Lantern (2008).mkv"],
                    True,
                ),
                (
                    "movie",
                    "incoming/Silent Lantern (2008).mp4",
                    ["incoming/Silent Lantern (2008).mp4"],
                    True,
                ),
            ],
        ),
        (
            "ambiguous_prefix_overlapping_videos",
            [
                "Signal.mkv",
                "Signal.2009.mkv",
                "Signal.2009.en.srt",
            ],
            [
                (
                    "ambiguous_subtitle",
                    "incoming/Signal.2009.en.srt",
                    ["incoming/Signal.2009.en.srt"],
                    True,
                ),
                (
                    "movie",
                    "incoming/Signal.2009.mkv",
                    ["incoming/Signal.2009.mkv"],
                    True,
                ),
                (
                    "movie",
                    "incoming/Signal.mkv",
                    ["incoming/Signal.mkv"],
                    True,
                ),
            ],
        ),
    ],
)
def test_subtitle_grouping_matrix(
    tmp_path: Path,
    label: str,
    files: list[str],
    expected_groups: list[tuple[str, str, list[str], bool]],
):
    del label
    media_root, mount = _make_verified_mount(tmp_path)
    incoming = media_root / "incoming"
    for name in files:
        (incoming / name).write_bytes(b"payload")

    # On case-insensitive macOS APFS, preserve actual on-disk names for the NFD case check.
    on_disk = sorted(os.listdir(incoming))
    with mount:
        scan = scan_incoming(mount, holds=Holds())

    if len(on_disk) == len(files):
        actual = [
            (
                g.group_kind,
                unicodedata.normalize("NFC", g.primary.relpath),
                sorted(unicodedata.normalize("NFC", m.relpath) for m in g.members),
                g.has_ambiguous_subtitle_claim,
            )
            for g in scan.groups
        ]
        expected_norm = [
            (
                kind,
                unicodedata.normalize("NFC", prim),
                sorted(unicodedata.normalize("NFC", m) for m in members),
                ambig,
            )
            for kind, prim, members, ambig in expected_groups
        ]
        assert actual == expected_norm


def test_no_follow_streaming_hash_and_mutation_detection(tmp_path: Path):
    media_root, mount = _make_verified_mount(tmp_path)
    incoming = media_root / "incoming"
    target = incoming / "Copper Meridian (2012).mkv"
    payload = b"0123456789abcdef" * 32  # 512 bytes
    target.write_bytes(payload)
    expected_digest = hashlib.sha256(payload).hexdigest()

    with mount:
        scan = scan_incoming(mount, holds=Holds())
        obs = scan.groups[0].primary
        incoming_fd = mount.child_fds["incoming"]

        # 1. Unchanged file hashes cleanly in multiple chunks.
        seen_chunks: list[int] = []
        ok_res = hash_observed_file(
            incoming_fd,
            obs,
            expected_dev=mount.root_dev,
            chunk_size=128,
            on_chunk=lambda _rel, idx: seen_chunks.append(idx),
        )
        assert ok_res.ok is True
        assert ok_res.sha256 == expected_digest
        assert seen_chunks == [1, 2, 3, 4]

        # 2. In-place append during hashing is detected immediately.
        mutated_once = False

        def append_mid_hash(_rel: str, idx: int) -> None:
            nonlocal mutated_once
            if idx == 1 and not mutated_once:
                mutated_once = True
                with target.open("ab") as fh:
                    fh.write(b"EXTRA")

        mut_res = hash_observed_file(
            incoming_fd,
            obs,
            expected_dev=mount.root_dev,
            chunk_size=128,
            on_chunk=append_mid_hash,
        )
        assert mut_res.ok is False
        assert mut_res.reason == "mutated_during_hash"

        # 3. Same-size overwrite + mtime bump during hashing is detected by post-fstat.
        target.write_bytes(payload)
        obs2 = scan_incoming(mount, holds=Holds()).groups[0].primary
        bumped = False

        def overwrite_mid_hash(_rel: str, idx: int) -> None:
            nonlocal bumped
            if idx == 1 and not bumped:
                bumped = True
                with target.open("r+b") as fh:
                    fh.seek(0)
                    fh.write(b"ZZZZ")
                os.utime(target, ns=(obs2.mtime_ns + 10_000, obs2.mtime_ns + 10_000))

        ow_res = hash_observed_file(
            incoming_fd,
            obs2,
            expected_dev=mount.root_dev,
            chunk_size=128,
            on_chunk=overwrite_mid_hash,
        )
        assert ow_res.ok is False
        assert ow_res.reason == "mutated_during_hash"

        # 4. Atomic unlink+replace with symlink during hashing is detected by post-lstat.
        target.write_bytes(payload)
        obs3 = scan_incoming(mount, holds=Holds()).groups[0].primary
        replaced = False
        outside = tmp_path / "swap.mkv"
        outside.write_bytes(payload)

        def swap_with_symlink_mid_hash(_rel: str, idx: int) -> None:
            nonlocal replaced
            if idx == 1 and not replaced:
                replaced = True
                target.unlink()
                os.symlink(outside, target)

        swap_res = hash_observed_file(
            incoming_fd,
            obs3,
            expected_dev=mount.root_dev,
            chunk_size=128,
            on_chunk=swap_with_symlink_mid_hash,
        )
        assert swap_res.ok is False
        assert swap_res.reason == "mutated_after_hash"

        # 5. Direct attempt to hash a symlink is rejected before open.
        link_res = hash_observed_file(
            incoming_fd,
            obs3,
            expected_dev=mount.root_dev,
            chunk_size=128,
        )
        assert link_res.ok is False
        assert link_res.reason == "source_missing_or_invalid"


def test_inode_only_tombstone_matches_every_state_and_is_never_superseded():
    holds = Holds(tombstones=frozenset({(1, 2, None, None), (1, 3, 10, 20)}))
    f = SimpleNamespace(source_dev=1, source_ino=2, size=99, mtime_ns=7)
    assert holds.excludes(f) and holds.superseded(f) == []
    changed = SimpleNamespace(source_dev=1, source_ino=3, size=11, mtime_ns=20)
    assert not holds.excludes(changed)
    assert holds.superseded(changed) == [(1, 3, 10, 20)]
