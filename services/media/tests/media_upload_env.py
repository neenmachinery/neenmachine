"""Shared synthetic media volume for upload tests (also imported by killed subprocesses)."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from pathlib import Path

from nm_svc_media import storage, upload_api
from nm_svc_media.config import (
    ENV_JELLYFIN_API_KEY,
    ENV_JELLYFIN_API_ORIGIN,
    ENV_JELLYFIN_WEB_URL,
    ENV_MEDIA_RESERVE_BYTES,
    ENV_MEDIA_ROOT,
    ENV_MEDIA_STABLE_SECONDS,
    ENV_MEDIA_VOLUME_UUID,
    ENV_MEDIA_WARNING_BYTES,
    MediaConfig,
    load_config,
)
from nm_svc_media.mount import BootVolumeFacts, MountCheckResult, MountGuard

TEST_UUID = "11111111-2222-4333-8444-555555555555"
RESERVE = 1_000_000
WARNING = 1_000


@dataclass
class Env:
    tmp: Path
    root: Path
    db: Path
    cfg: MediaConfig
    free: list[int] = field(default_factory=lambda: [10**12])

    def guard(self, cfg: MediaConfig | None = None) -> MountGuard:
        mount_point = self.root.parent
        mount_dev = os.lstat(mount_point).st_dev
        info = {
            "MountPoint": str(mount_point),
            "VolumeUUID": TEST_UUID,
            "Bootable": False,
            "SystemImage": False,
            "OSInternalMedia": False,
            "Locked": False,
            "WritableVolume": True,
            "APFSVolumeGroupID": "12345678-1234-4123-8123-1234567890AB",
        }
        return MountGuard(
            cfg or self.cfg,
            disk_info_reader=lambda _t: info,
            boot_facts_reader=lambda: BootVolumeFacts(
                boot_devs=frozenset({mount_dev + 999}),
                volume_group_id="AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE",
            ),
            free_bytes_reader=lambda _fd: self.free[0],
            platform_name="darwin",
        )

    @property
    def incoming(self) -> Path:
        return self.root / "incoming"

    @property
    def private(self) -> Path:
        return self.root / ".staging" / ".web-uploads"


def make_env(tmp: Path, *, init: bool = True) -> Env:
    mount_point = (tmp / "ext_vol").resolve()
    mount_point.mkdir(exist_ok=True)
    root = mount_point / "media"
    db = tmp / "data" / "media.db"
    cfg = load_config(
        {
            ENV_MEDIA_ROOT: str(root),
            ENV_MEDIA_VOLUME_UUID: TEST_UUID,
            ENV_MEDIA_STABLE_SECONDS: "60",
            ENV_MEDIA_RESERVE_BYTES: str(RESERVE),
            ENV_MEDIA_WARNING_BYTES: str(WARNING),
            ENV_JELLYFIN_API_ORIGIN: "http://127.0.0.1:8096",
            ENV_JELLYFIN_API_KEY: "upload-test-token",
            ENV_JELLYFIN_WEB_URL: "http://jellyfin:8096",
        }
    )
    env = Env(tmp=tmp, root=root, db=db, cfg=cfg)
    if init:
        storage.initialize(db)
        assert env.guard().init_layout().ok
    return env


def make_app(env: Env, reconcile_lock, owner):
    """The real media app on the scratch volume (no scheduler)."""
    from nm_svc_media.app import create_app
    from nm_svc_media.jellyfin import JellyfinProbeResult

    return create_app(
        config_loader=lambda: env.cfg,
        mount_checker=lambda _c: MountCheckResult(ok=True, layout_verified=True),
        jellyfin_prober=lambda _c: JellyfinProbeResult(state="reachable"),
        database=env.db,
        enable_scheduler=False,
        mount_guard_factory=env.guard,
        reconcile_lock=reconcile_lock,
        upload_owner=owner,
    )


HANG_GUARD = 10.0


async def join_or_fail(task: asyncio.Task, on_timeout, what: str) -> None:
    """Wait for `task` at most HANG_GUARD; on timeout run `on_timeout` (release the
    barrier the task may hold) and fail. Never an unbounded wait."""
    done, _ = await asyncio.wait({task}, timeout=HANG_GUARD)
    if task not in done:
        on_timeout()
        raise AssertionError(f"{what} did not end within {HANG_GUARD} s")


async def drain(*tasks: asyncio.Task) -> None:
    """Bounded teardown: cancel `tasks`, then join them and every chunk owner task."""
    for t in tasks:
        t.cancel()
    pending = {*tasks, *upload_api._OWNERS}
    if pending:
        _, left = await asyncio.wait(pending, timeout=HANG_GUARD)
        assert not left, f"{len(left)} task(s) did not drain within {HANG_GUARD} s"
