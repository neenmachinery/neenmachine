"""Shared web setup for service apps: env loading, the request guard, and the revision."""

import subprocess
from pathlib import Path

from fastapi import FastAPI

from .config import load_env
from .trust import RequestGuard

# The workspace installs nm_core editable, so the source tree locates the repo.
REPO_ROOT = Path(__file__).resolve().parents[3]


def install_guard(
    app: FastAPI, *, origin_exempt_paths: frozenset[str] = frozenset()
) -> None:
    """Load the repo .env and reject cross-origin or disallowed mutations.

    Call once per app. For independently authenticated webhooks only, pass
    exact full paths in origin_exempt_paths to skip the browser-origin check
    (not the login check).
    """
    load_env(REPO_ROOT)
    app.add_middleware(RequestGuard, origin_exempt_paths=origin_exempt_paths)


def _revision() -> str:
    """Short git sha of the checkout, read once so testers can see what is deployed."""
    try:
        return (
            subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            ).stdout.strip()
            or "unknown"
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"


REVISION = _revision()
