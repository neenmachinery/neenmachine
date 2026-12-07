"""Create a small JSON service with an in-process scheduler and its web page."""

import errno
import socket
from pathlib import Path

from nm_core.manifest import LOOPBACK

from .render import module_name

_APP = """from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from nm_core.manifest import load_manifest
from nm_core.scheduler import scheduled
from nm_core.web import install_guard

manifest = load_manifest(Path(__file__).resolve().parents[2] / "service.toml")


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with scheduled(manifest):
        yield


app = FastAPI(lifespan=lifespan, openapi_url=None)
install_guard(app, manifest.name)


@app.get(f"{{manifest.route}}/api/hello")
def hello():
    return {{"message": "hello from {name}"}}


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


_PAGE = """import {{ type LoaderFunctionArgs, useLoaderData }} from 'react-router'
import {{ readJson }} from '../api'
import {{ PageHeader }} from '../ui'

export async function loader({{ request }}: LoaderFunctionArgs): Promise<{{ message: string }}> {{
  const response = await fetch('/{name}/api/hello', {{ signal: request.signal, cache: 'no-store' }})
  return readJson(response, (body) => typeof body?.message === 'string')
}}

export function Component() {{
  const {{ message }} = useLoaderData<typeof loader>()
  return (
    <main className="page">
      <title>{name} · neenmachine</title>
      <PageHeader title="{name}" />
      <div className="page-body">
        <p className="lede">{{message}}</p>
      </div>
    </main>
  )
}}
"""

_PAGES = "const pages: Page[] = [\n"


def register(routes: str, name: str) -> str:
    """Return web/src/main.tsx source with a nav and route entry for the page."""
    head, found, tail = routes.partition(_PAGES)
    entries, end, rest = tail.partition("]\n")
    if not found or not end:
        raise ValueError(f"cannot find `{_PAGES.strip()} ... ]` in web/src/main.tsx")
    entry = f"  {{ path: '/{name}', name: '{name}', lazy: () => import('./pages/{name}') }},\n"
    return head + found + entries + entry + end + rest


def create(
    directory: Path, pages: Path, name: str, port: int, created: list[Path]
) -> str:
    package = f"neenmachine-service-{name}"
    module = module_name(name)
    source = directory / "src" / module
    for path in (directory, source.parent, source):
        path.mkdir()
        created.append(path)
    files = {
        directory
        / "service.toml": f'name = "{name}"\nroute = "/{name}"\nport = {port}\n',
        directory / "pyproject.toml": f'''[project]
name = "{package}"
version = "0.1.0"
requires-python = ">=3.14"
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
        pages / f"{name}.tsx": _PAGE.format(name=name),
    }
    for path, content in files.items():
        with path.open("x", encoding="utf-8") as file:
            created.append(path)
            file.write(content)
    return package
