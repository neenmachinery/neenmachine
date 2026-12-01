"""Create a small service that uses the core UI and in-process scheduler."""

import errno
import socket
from pathlib import Path

from nm_core.manifest import LOOPBACK

from .render import module_name

_APP = """from asyncio import to_thread
from concurrent.futures import Future
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event, Thread

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from nm_core.config import load_env
from nm_core.manifest import load_manifest
from nm_core.scheduler import run_scheduler
from nm_core.web import mount_ui

repo = Path(__file__).resolve().parents[4]
load_env(repo)
manifest = load_manifest(repo / "services" / "{name}" / "service.toml")


@asynccontextmanager
async def lifespan(app: FastAPI):
    stop = Event()
    ready: Future[None] = Future()
    scheduler = Thread(
        target=run_scheduler,
        args=(manifest, stop),
        kwargs={{"ready": ready}},
        daemon=True,
    )
    scheduler.start()
    try:
        await to_thread(ready.result, timeout=10)
    except BaseException:
        # Startup timed out or failed; do not wait for a stuck scheduler.
        stop.set()
        raise
    try:
        yield
    finally:
        stop.set()
        await to_thread(scheduler.join)


app = FastAPI(lifespan=lifespan, openapi_url=None)
templates = mount_ui(app, manifest.route, Path(__file__).parent / "templates")


@app.get(manifest.route, response_class=HTMLResponse)
def page(request: Request):
    return templates.TemplateResponse(request, "index.html")


@app.get(f"{{manifest.route}}/healthz")
def healthz():
    return {{"status": "ok"}}
"""


def next_port(reserved: set[int]) -> int:
    for port in range(8100, 65536):
        if port not in reserved:
            with socket.socket() as probe:
                try:
                    probe.bind((LOOPBACK, port))
                except OSError as exc:
                    if exc.errno != errno.EADDRINUSE:
                        raise
                else:
                    return port
    raise ValueError("no free service port")


def create(directory: Path, name: str, port: int, created: list[Path]) -> str:
    package = f"neenmachine-service-{name}"
    module = module_name(name)
    source = directory / "src" / module
    for path in (directory, source.parent, source, source / "templates"):
        path.mkdir()
        created.append(path)
    files = {
        directory
        / "service.toml": f'name = "{name}"\nroute = "/{name}"\nport = {port}\n',
        directory / "pyproject.toml": f'''[project]
name = "{package}"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = ["neenmachine-core"]

[build-system]
requires = ["uv_build>=0.13,<0.14"]
build-backend = "uv_build"

[tool.uv.sources]
neenmachine-core = {{ workspace = true }}

[tool.uv.build-backend]
module-name = "{module}"
''',
        source / "__init__.py": "",
        source / "app.py": _APP.format(name=name),
        source / "templates/index.html": (
            '{% extends "nm_base.html" %}\n'
            f"{{% block title %}}{name}{{% endblock %}}\n"
            f"{{% block content %}}<h1>{name}</h1>{{% endblock %}}\n"
        ),
    }
    for path, content in files.items():
        with path.open("x", encoding="utf-8") as file:
            created.append(path)
            file.write(content)
    return package
