"""Mount the shared stylesheet and build templates for a FastAPI app."""

import subprocess
from datetime import datetime
from importlib.resources import files
from pathlib import Path

from fastapi import FastAPI, Response
from fastapi.templating import Jinja2Templates
from jinja2 import (
    ChoiceLoader,
    Environment,
    FileSystemLoader,
    PackageLoader,
    select_autoescape,
)

from . import cron
from ._validation import service_route
from .config import load_env
from .manifest import ManifestError, discover
from .trust import RequestGuard

# The workspace installs nm_core editable, so the source tree locates the repo.
REPO_ROOT = Path(__file__).resolve().parents[3]


def _nav() -> list[dict[str, str]]:
    """Name and route of every service page except the dashboard, for the shared nav."""
    try:
        return [
            {"name": m.name, "route": m.route}
            for m in discover(REPO_ROOT)
            if m.route != "/"
        ]
    except ManifestError:
        return []  # a broken manifest must not break pages; the dashboard reports it


def mount_ui(
    app: FastAPI,
    route: str,
    templates_dir: Path,
    *,
    origin_exempt_paths: frozenset[str] = frozenset(),
) -> Jinja2Templates:
    """Mount <route>/_nm/base.css and return templates that can extend nm_base.html.

    Call once per app. Pass the manifest route (or '/' for the dashboard), as
    seen by the browser. Register service page routes separately. The base
    template exposes title and content blocks, a nav to every discovered
    service, and the PWA head tags; the dashboard serves the PWA files.
    For independently authenticated webhooks only, pass exact full paths in
    origin_exempt_paths to skip the browser-origin check (not the login check).
    """
    prefix = "" if route == "/" else service_route(route)
    load_env(REPO_ROOT)
    app.add_middleware(RequestGuard, origin_exempt_paths=origin_exempt_paths)
    css_path = f"{prefix}/_nm/base.css"
    css = files("nm_core").joinpath("static", "base.css").read_bytes()

    @app.get(css_path, include_in_schema=False, response_class=Response)
    def shared_stylesheet() -> Response:
        return Response(css, media_type="text/css")

    env = Environment(
        loader=ChoiceLoader(
            [PackageLoader("nm_core"), FileSystemLoader(templates_dir)]
        ),
        autoescape=select_autoescape(),
    )
    env.globals["nm_css_path"] = css_path
    env.globals["nm_nav"] = _nav()
    env.globals["nm_revision"] = REVISION
    env.globals["local_time"] = local_time
    return Jinja2Templates(env=env)


def local_time(iso: str) -> str:
    """Render an ISO timestamp in the schedule zone, e.g. 'Mon 30 Nov 22:58 PST'."""
    return (
        datetime.fromisoformat(iso)
        .astimezone(cron.schedule_zone())
        .strftime("%a %d %b %H:%M %Z")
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
    except (OSError, subprocess.SubprocessError):
        return "unknown"


REVISION = _revision()
