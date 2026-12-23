"""Focused tests for deploy-only `bin/nm media-init [--verify-only]` and `init_cli`."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from nm_core import config as core_config
from nm_core.errors import SafeError
from nm_platform import cli, media_init
from nm_svc_media.config import (
    ENV_JELLYFIN_API_KEY,
    ENV_MEDIA_ROOT,
    ENV_MEDIA_VOLUME_UUID,
    load_config,
)
from nm_svc_media.init_cli import run_cli
from nm_svc_media.mount import LAYOUT_DIRS, BootVolumeFacts, MountGuard

TEST_UUID = "11111111-2222-4333-8444-555555555555"
CANARY_SECRET = "super-secret-api-key-never-forwarded"


def test_bin_nm_media_init_is_deploy_only(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setattr(cli, "REPO", tmp_path / "non-deploy")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(core_config, "DEPLOY", Path("fun/machine/.worktrees/deploy"))
    monkeypatch.setattr(cli.os, "getuid", lambda: 501)

    for argv in (["nm", "media-init"], ["nm", "media-init", "--verify-only"]):
        monkeypatch.setattr(sys, "argv", argv)
        assert cli.main() == 1
        err = capsys.readouterr().err
        assert "deploy" in err
        assert str(tmp_path / "fun/machine/.worktrees/deploy") in err


def test_platform_media_init_scrubs_env_and_validates_protocol(monkeypatch):
    real_popen = subprocess.Popen
    captured_envs: list[dict[str, str]] = []
    captured_cmds: list[list[str]] = []

    def make_fake_popen(stdout_line: str, returncode: int):
        def fake_popen(args, **kwargs):
            captured_cmds.append(list(args))
            captured_envs.append(dict(kwargs.get("env") or {}))
            script = (
                f"import sys; sys.stdout.write({stdout_line!r}); "
                f"sys.stdout.flush(); sys.exit({returncode})"
            )
            return real_popen(
                [sys.executable, "-I", "-c", script],
                stdin=kwargs.get("stdin"),
                stdout=kwargs.get("stdout"),
                stderr=kwargs.get("stderr"),
                start_new_session=kwargs.get("start_new_session", False),
            )

        return fake_popen

    env = {
        "PATH": "/usr/bin:/bin",
        ENV_MEDIA_ROOT: "/Volumes/canary-disk/media",
        ENV_MEDIA_VOLUME_UUID: TEST_UUID,
        ENV_JELLYFIN_API_KEY: CANARY_SECRET,
        "LINQ_API_KEY": "linq-secret-canary",
    }

    # Initialized success.
    monkeypatch.setattr(
        media_init.subprocess,
        "Popen",
        make_fake_popen(
            '{"schema_version":1,"ok":true,"action":"initialized","created_count":5}\n',
            0,
        ),
    )
    out = io.StringIO()
    assert media_init.run_command(verify_only=False, environ=env, stdout=out) == 0
    assert captured_cmds[-1] == [sys.executable, "-I", "-m", "nm_svc_media.init_cli"]
    assert ENV_JELLYFIN_API_KEY not in captured_envs[-1]
    assert "LINQ_API_KEY" not in captured_envs[-1]
    assert ENV_MEDIA_ROOT in captured_envs[-1]
    assert ENV_MEDIA_VOLUME_UUID in captured_envs[-1]
    assert "initialized media layout (5 created, verified)" in out.getvalue()
    assert "/Volumes/canary-disk/media" not in out.getvalue()
    assert TEST_UUID not in out.getvalue()

    # --verify-only success.
    monkeypatch.setattr(
        media_init.subprocess,
        "Popen",
        make_fake_popen(
            '{"schema_version":1,"ok":true,"action":"verified","created_count":0}\n',
            0,
        ),
    )
    out_verify = io.StringIO()
    assert media_init.run_command(verify_only=True, environ=env, stdout=out_verify) == 0
    assert captured_cmds[-1] == [
        sys.executable,
        "-I",
        "-m",
        "nm_svc_media.init_cli",
        "--verify-only",
    ]
    assert out_verify.getvalue() == "media-init: verified media layout\n"

    # --verify-only refuses a helper claiming action=initialized.
    monkeypatch.setattr(
        media_init.subprocess,
        "Popen",
        make_fake_popen(
            '{"schema_version":1,"ok":true,"action":"initialized","created_count":1}\n',
            0,
        ),
    )
    with pytest.raises(SafeError, match="helper_failed"):
        media_init.run_command(verify_only=True, environ=env, stdout=io.StringIO())

    # Domain refusal code maps to fixed safe error without echoing paths or UUID.
    monkeypatch.setattr(
        media_init.subprocess,
        "Popen",
        make_fake_popen(
            '{"schema_version":1,"ok":false,"error_code":"populated_unknown_layout"}\n',
            2,
        ),
    )
    with pytest.raises(SafeError) as exc:
        media_init.run_command(verify_only=False, environ=env, stdout=io.StringIO())
    assert "populated_unknown_layout" in str(exc.value)
    assert "/Volumes/canary-disk/media" not in str(exc.value)
    assert TEST_UUID not in str(exc.value)


def test_init_cli_end_to_end_json_protocol(tmp_path: Path):
    mount_point = (tmp_path / "ext").resolve()
    mount_point.mkdir()
    media_root = mount_point / "media"
    mount_dev = os.lstat(mount_point).st_dev

    cfg = load_config(
        {ENV_MEDIA_ROOT: str(media_root), ENV_MEDIA_VOLUME_UUID: TEST_UUID}
    )

    def make_guard(c):
        return MountGuard(
            c,
            disk_info_reader=lambda _t: {
                "MountPoint": str(mount_point),
                "VolumeUUID": TEST_UUID,
                "Bootable": False,
                "WritableVolume": True,
            },
            boot_facts_reader=lambda: BootVolumeFacts(
                boot_devs=frozenset({mount_dev + 999})
            ),
            platform_name="darwin",
        )

    # --verify-only before init exits 2 with root_missing and no paths/UUID.
    out1 = io.StringIO()
    assert (
        run_cli(
            ["--verify-only"],
            config_loader=lambda: cfg,
            guard_factory=make_guard,
            stdout=out1,
        )
        == 2
    )
    payload1 = json.loads(out1.getvalue())
    assert payload1 == {
        "schema_version": 1,
        "ok": False,
        "error_code": "root_missing",
    }
    assert str(media_root) not in out1.getvalue()
    assert TEST_UUID not in out1.getvalue()

    # Init succeeds and creates root + 4 fixed dirs.
    out2 = io.StringIO()
    assert (
        run_cli(
            [],
            config_loader=lambda: cfg,
            guard_factory=make_guard,
            stdout=out2,
        )
        == 0
    )
    payload2 = json.loads(out2.getvalue())
    assert payload2 == {
        "schema_version": 1,
        "ok": True,
        "action": "initialized",
        "created_count": 5,
    }
    assert all((media_root / name).is_dir() for name in LAYOUT_DIRS)

    # --verify-only after init exits 0 with verified.
    out3 = io.StringIO()
    assert (
        run_cli(
            ["--verify-only"],
            config_loader=lambda: cfg,
            guard_factory=make_guard,
            stdout=out3,
        )
        == 0
    )
    assert json.loads(out3.getvalue()) == {
        "schema_version": 1,
        "ok": True,
        "action": "verified",
        "created_count": 0,
    }

    # Unknown CLI argument exits 1.
    assert run_cli(["--unknown"], stdout=io.StringIO()) == 1
