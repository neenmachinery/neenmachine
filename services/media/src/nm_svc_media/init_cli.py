"""Subprocess CLI entry point owned by `services/media` for `bin/nm media-init`.

Invoked by `nm_platform.media_init` as `python -I -m nm_svc_media.init_cli`
so platform never imports any `nm_svc_*` package while `services/media` remains
the single owner of config parsing, `MountGuard`, and layout initialization.

Wire protocol v1 (single-line strict JSON on stdout; exit 0 ok, exit 2 refusal):
- success -> `{"schema_version":1,"ok":true,"action":"initialized"|"verified","created_count":N}`
- refusal -> `{"schema_version":1,"ok":false,"error_code":"..."}`

Never prints absolute paths, volume UUIDs, secrets, or private URLs.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import TextIO

from .config import MediaConfig, load_config
from .mount import MediaInitResult, MountGuard

SCHEMA_VERSION = 1


def _emit(out: TextIO, payload: dict[str, object]) -> None:
    encoded = json.dumps(payload, separators=(",", ":"), allow_nan=False) + "\n"
    written = out.write(encoded)
    if type(written) is not int or written != len(encoded):
        raise OSError("short write on protocol stdout")
    out.flush()


def run_cli(
    argv: list[str],
    *,
    config_loader: Callable[[], MediaConfig] = load_config,
    guard_factory: Callable[[MediaConfig], MountGuard] = MountGuard,
    stdout: TextIO | None = None,
) -> int:
    """Execute `media-init` with optional `--verify-only` and emit fixed JSON."""
    out = sys.stdout if stdout is None else stdout
    if argv == []:
        verify_only = False
    elif argv == ["--verify-only"]:
        verify_only = True
    else:
        return 1

    try:
        cfg = config_loader()
        result: MediaInitResult = guard_factory(cfg).init_layout(
            verify_only=verify_only
        )
    except OSError, ValueError:
        return 1

    if result.ok and result.action in ("initialized", "verified"):
        _emit(
            out,
            {
                "schema_version": SCHEMA_VERSION,
                "ok": True,
                "action": result.action,
                "created_count": len(result.created_dirs),
            },
        )
        return 0

    _emit(
        out,
        {
            "schema_version": SCHEMA_VERSION,
            "ok": False,
            "error_code": result.error_code or "root_inaccessible",
        },
    )
    return 2


def main() -> int:
    return run_cli(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
