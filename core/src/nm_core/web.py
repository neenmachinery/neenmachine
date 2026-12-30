"""Shared web setup for service apps: env loading, the request guard, and the revision."""

import os
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .config import load_env
from .db import DatabaseBusy
from .logging import configure_logging
from .trust import RequestGuard

# The workspace installs nm_core editable, so the source tree locates the repo.
REPO_ROOT = Path(__file__).resolve().parents[3]


def install_guard(
    app: FastAPI,
    service: str,
    *,
    origin_exempt_paths: frozenset[str] = frozenset(),
    env_keys: frozenset[str] | None = None,
) -> None:
    """Load the repo .env, send nm_core logs to <service>.log from startup, reject
    cross-origin or disallowed mutations, and map DatabaseBusy to 503 with Retry-After.

    Call once per app. For independently authenticated webhooks only, pass
    exact full paths in origin_exempt_paths to skip the browser-origin check
    (not the login check).
    """
    if env_keys is None:
        load_env(REPO_ROOT)
    else:
        settings = dict(os.environ)
        load_env(REPO_ROOT, environ=settings)
        for key in env_keys & settings.keys():
            os.environ.setdefault(key, settings[key])
    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        configure_logging(service)
        async with inner(app) as state:
            yield state

    app.router.lifespan_context = lifespan
    app.add_middleware(RequestGuard, origin_exempt_paths=origin_exempt_paths)
    app.add_exception_handler(DatabaseBusy, _database_busy)


def request_author(request: Request) -> tuple[str | None, str | None]:
    """The X-Neenmachine-Author claim and the Serve login, raw; each caller picks its fallback.

    Raises ValueError for a claim that is not one name of 1-100 printable characters.
    """
    logins = request.headers.getlist("tailscale-user-login")
    login = (logins[0] or None) if len(logins) == 1 else None
    claims = request.headers.getlist("x-neenmachine-author")
    if not claims:
        return None, login
    claim = claims[0].strip()
    if len(claims) != 1 or not 1 <= len(claim) <= 100 or not claims[0].isprintable():
        raise ValueError(
            "X-Neenmachine-Author must be a single name of 1–100 printable characters."
        )
    return claim, login


def is_admin(request: Request) -> bool:
    """True when the one Serve login equals NM_ADMIN_LOGIN (unset: nobody is admin)."""
    login = os.getenv("NM_ADMIN_LOGIN")
    return bool(login) and request.headers.getlist("tailscale-user-login") == [login]


async def _database_busy(request: Request, exc: DatabaseBusy) -> JSONResponse:
    return JSONResponse(
        {"code": "database_busy", "detail": str(exc)},
        status_code=503,
        headers={"Retry-After": "1", "Cache-Control": "no-store"},
    )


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
    except OSError, subprocess.SubprocessError:
        return "unknown"


REVISION = _revision()
