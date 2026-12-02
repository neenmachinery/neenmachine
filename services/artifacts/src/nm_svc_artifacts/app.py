import logging
import os
import re
from asyncio import CancelledError, create_task, get_running_loop
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager, closing, contextmanager, suppress
from functools import partial
from pathlib import Path
from threading import Event
from typing import Annotated, Literal
from unicodedata import category, normalize

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from nm_core.config import data_dir
from nm_core.db import connect
from nm_core.web import install_guard
from pydantic import AfterValidator, BaseModel, Field
from starlette.datastructures import MutableHeaders
from starlette.responses import MalformedRangeHeader, RangeNotSatisfiable

from .pages import (
    MAX_ARCHIVE_BYTES,
    MAX_ASSET_BYTES,
    MAX_FILES,
    MAX_PATH_BYTES,
    MAX_PATH_SEGMENTS,
    MAX_SNAPSHOT_BYTES,
    ArtifactNotFound,
    ArtifactSource,
    FolderSource,
    InvalidBundle,
    PageNotFound,
    PagePublisher,
    PublicationCancelled,
    UploadSource,
)
from .presentation import file_headers, kind, mime_type, sanitize_name
from .storage import FolderConflict, FolderNotFound, Storage
from .upload import read_upload

_FILES = "/artifacts/api/files"
_FOLDERS = "/artifacts/api/folders"
_PAGES = "/artifacts/api/pages"
_HOST_LABEL = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
_PAGES_ORIGIN = re.compile(rf"https://({_HOST_LABEL}(?:\.{_HOST_LABEL})*):10000")
_LOG = logging.getLogger(__name__)


@contextmanager
def open_storage(root: Path):
    with closing(connect("artifacts")) as db:
        storage = Storage(db, root)
        storage.recover()
        yield storage


@asynccontextmanager
async def lifespan(app: FastAPI):
    root = Path(
        os.getenv("NM_ARTIFACTS_DIR") or data_dir() / "artifacts" / "blobs"
    ).expanduser()
    max_bytes = int(os.getenv("NM_ARTIFACTS_MAX_BYTES", str(2 * 1024**3)))
    if max_bytes < 0:
        raise ValueError("NM_ARTIFACTS_MAX_BYTES must be nonnegative")
    origin = os.getenv("NM_PAGES_ORIGIN", "")
    match = _PAGES_ORIGIN.fullmatch(origin)
    if match is None or len(match[1]) > 253:
        raise ValueError("NM_PAGES_ORIGIN must be an exact https://host:10000 origin")
    with ThreadPoolExecutor(max_workers=1) as executor:
        run = app.state.run_storage = partial(
            get_running_loop().run_in_executor, executor
        )
        stack = ExitStack()
        try:
            app.state.storage = await run(stack.enter_context, open_storage(root))
            app.state.publisher = PagePublisher(app.state.storage)
            app.state.pages_origin = origin
            app.state.max_bytes = max_bytes
            yield
        finally:
            await run(stack.close)


api = FastAPI(lifespan=lifespan, openapi_url=None)
install_guard(api)


async def app(scope, receive, send):
    if scope["type"] != "http" or not re.fullmatch(
        rf"{_FILES}/[^/]+/raw/?", scope["path"]
    ):
        await api(scope, receive, send)
        return

    # Wrap the whole app so framework error responses get the headers too.
    async def send_raw(message):
        if message["type"] == "http.response.start":
            headers = MutableHeaders(scope=message)
            headers["X-Content-Type-Options"] = "nosniff"
            headers["Content-Security-Policy"] = "sandbox"
        await send(message)

    await api(scope, receive, send_raw)


def artifact(row):
    url = f"{_FILES}/{row['id']}/raw"
    return {
        **dict(row),
        "kind": kind(row["mime"], row["name"]),
        "raw_url": url,
        "download_url": f"{url}?download=1",
    }


@api.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    error = exc.errors()[0]
    return JSONResponse({"detail": f"{error['loc'][-1]}: {error['msg']}"}, 422)


@api.exception_handler(FolderNotFound)
async def folder_not_found(request: Request, exc: FolderNotFound):
    return JSONResponse({"detail": "Folder not found"}, 404)


@api.exception_handler(FolderConflict)
async def folder_conflict(request: Request, exc: FolderConflict):
    return JSONResponse({"detail": str(exc)}, 409)


def validate_folder_name(name: str) -> str:
    name = normalize("NFC", name)
    if (
        not 1 <= len(name) <= 100
        or name != name.strip()
        or name in {".", ".."}
        or "/" in name
        or any(category(char) in {"Cc", "Cf", "Cs"} for char in name)
    ):
        raise ValueError(
            "Use 1–100 characters without slashes, controls, or surrounding whitespace; not . or .."
        )
    return name


FolderName = Annotated[str, AfterValidator(validate_folder_name)]
FolderId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class FolderCreate(BaseModel):
    name: FolderName
    parent_id: FolderId | None = None


class FolderPatch(BaseModel):
    name: FolderName | None = None
    parent_id: FolderId | None = None


@api.post(_FOLDERS, status_code=201)
async def create_folder(request: Request, folder: FolderCreate):
    return await request.app.state.run_storage(
        request.app.state.storage.create_folder, folder.name, folder.parent_id
    )


@api.patch(f"{_FOLDERS}/{{id}}")
async def update_folder(request: Request, id: str, folder: FolderPatch):
    changes = folder.model_dump(exclude_unset=True)
    if "name" in changes and folder.name is None:
        raise HTTPException(422, "name cannot be null")
    if not changes:
        raise HTTPException(422, "Provide name or parent_id")
    return await request.app.state.run_storage(
        request.app.state.storage.update_folder, id, changes
    )


@api.delete(f"{_FOLDERS}/{{id}}", status_code=204)
async def delete_folder(request: Request, id: str):
    await request.app.state.run_storage(request.app.state.storage.delete_folder, id)
    return Response(status_code=204)


@api.post(_FILES, status_code=201)
async def upload(request: Request, folder: str = ""):
    storage = request.app.state.storage
    run = request.app.state.run_storage
    if folder:
        await run(storage.get_folder, folder)
    # Queue cleanup on the same worker even if an await is cancelled.
    stack = ExitStack()
    try:
        file = await run(stack.enter_context, storage.stage())
        filename, name, hint, size, sha = await read_upload(
            request, file, request.app.state.max_bytes, text_field=b"name"
        )
        name = sanitize_name(filename if name is None else name)
        return artifact(
            await run(
                request.app.state.publisher.add_artifact,
                file,
                name,
                mime_type(name, hint),
                size,
                sha,
                folder or None,
            )
        )
    finally:
        await run(stack.close)


@api.get(_FILES)
async def list_files(
    request: Request,
    q: Annotated[str, Query(max_length=4096)] = "",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    folder: str | None = None,
    everywhere: Literal["1"] | None = None,
):
    rows, total, folders, path = await request.app.state.run_storage(
        request.app.state.storage.list, q, limit, offset, folder, everywhere == "1"
    )
    return {
        "folders": folders,
        "items": [artifact(row) for row in rows],
        "path": path,
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@api.get(f"{_FILES}/{{id}}")
async def get_file(request: Request, id: str):
    row = await request.app.state.run_storage(request.app.state.storage.get, id)
    if row is None:
        raise HTTPException(404, "Artifact not found")
    return artifact(row)


class FileMove(BaseModel):
    folder_id: FolderId | None


@api.patch(f"{_FILES}/{{id}}")
async def move_file(request: Request, id: str, move: FileMove):
    row = await request.app.state.run_storage(
        request.app.state.storage.move_file, id, move.folder_id
    )
    if row is None:
        raise HTTPException(404, "Artifact not found")
    return artifact(row)


class RawFileResponse(FileResponse):
    @classmethod
    def _parse_range_header(cls, value, size):
        if "," in value.partition("=")[2]:
            return []  # Starlette sends the whole file for an empty range set.
        try:
            return super()._parse_range_header(value, size)
        except MalformedRangeHeader as exc:
            raise HTTPException(
                400, "Malformed Range header", {"Accept-Ranges": "bytes"}
            ) from exc
        except RangeNotSatisfiable as exc:
            raise HTTPException(
                416,
                "Range not satisfiable",
                {"Accept-Ranges": "bytes", "Content-Range": f"bytes */{exc.max_size}"},
            ) from exc


async def pin_raw(request: Request, id: str):
    storage = request.app.state.storage
    run = request.app.state.run_storage
    stack = ExitStack()
    try:
        try:
            pinned = await run(stack.enter_context, storage.pin(id))
        except OSError:
            _LOG.exception("Cannot read blob for artifact %s", id)
            raise HTTPException(500, "Artifact blob unavailable") from None
        if pinned is None:
            raise HTTPException(404, "Artifact not found")
        yield pinned
    finally:
        await run(stack.close)


@api.api_route(f"{_FILES}/{{id}}/raw", methods=["GET", "HEAD"])
async def raw(
    pinned: Annotated[tuple, Depends(pin_raw, scope="request")], download: str = ""
):
    row, path, info = pinned
    return RawFileResponse(
        path,
        stat_result=info,
        headers={
            **file_headers(row["mime"], row["name"], download == "1"),
            # An id's bytes, name and type never change, so the browser may keep them.
            "Cache-Control": "private, max-age=31536000, immutable",
        },
    )


@api.delete(f"{_FILES}/{{id}}", status_code=204)
async def delete(request: Request, id: str):
    if not await request.app.state.run_storage(request.app.state.storage.delete, id):
        raise HTTPException(404, "Artifact not found")
    return Response(status_code=204)


@api.exception_handler(InvalidBundle)
async def invalid_bundle(request: Request, exc: InvalidBundle):
    return JSONResponse({"detail": str(exc)}, 422)


@api.exception_handler(ArtifactNotFound)
async def source_not_found(request: Request, exc: ArtifactNotFound):
    return JSONResponse({"detail": "Artifact not found"}, 404)


@api.exception_handler(PageNotFound)
async def page_not_found(request: Request, exc: PageNotFound):
    return JSONResponse({"detail": "Page not found"}, 404)


class ArtifactInput(BaseModel, extra="forbid"):
    artifact_id: str


class FolderInput(BaseModel, extra="forbid"):
    folder_id: str


class ArtifactCreate(ArtifactInput):
    title: str


class FolderPageCreate(FolderInput):
    title: str


def page_facts(request, row):
    return {**dict(row), "url": f"{request.app.state.pages_origin}/p/{row['id']}/"}


async def publish(request, operation, *args):
    cancelled = Event()

    async def watch_disconnect():
        while (await request.receive())["type"] != "http.disconnect":
            pass
        cancelled.set()

    watcher = create_task(watch_disconnect())
    try:
        row = await request.app.state.run_storage(operation, *args, cancelled)
        return page_facts(request, row)
    except CancelledError:
        cancelled.set()
        raise
    except PublicationCancelled as exc:
        raise HTTPException(400, "Publication cancelled") from exc
    finally:
        watcher.cancel()
        with suppress(CancelledError):
            await watcher


@asynccontextmanager
async def page_upload(request, *, text_field):
    state = request.app.state
    stack = ExitStack()
    try:
        file = await state.run_storage(stack.enter_context, state.storage.stage())
        filename, text, _, _, _ = await read_upload(
            request, file, MAX_ARCHIVE_BYTES, text_field=text_field
        )
        yield UploadSource(sanitize_name(filename), file), text
    finally:
        await state.run_storage(stack.close)


@api.post(_PAGES, status_code=201)
async def create_page(request: Request):
    async with page_upload(request, text_field=b"title") as (source, title):
        return await publish(
            request,
            request.app.state.publisher.create,
            source,
            source.name if title is None else title,
        )


@api.post(f"{_PAGES}/from-artifact", status_code=201)
async def create_page_from_artifact(request: Request, source: ArtifactCreate):
    return await publish(
        request,
        request.app.state.publisher.create,
        ArtifactSource(source.artifact_id),
        source.title,
    )


@api.post(f"{_PAGES}/from-folder", status_code=201)
async def create_page_from_folder(request: Request, source: FolderPageCreate):
    return await publish(
        request,
        request.app.state.publisher.create,
        FolderSource(source.folder_id),
        source.title,
    )


@api.get(_PAGES)
async def list_pages(request: Request):
    state = request.app.state
    return [
        page_facts(request, row)
        for row in await state.run_storage(state.publisher.list)
    ]


@api.get(f"{_PAGES}/{{id}}")
async def get_page(request: Request, id: str):
    state = request.app.state
    return page_facts(request, await state.run_storage(state.publisher.get, id))


@api.put(f"{_PAGES}/{{id}}")
async def replace_page(request: Request, id: str):
    async with page_upload(request, text_field=None) as (source, _):
        return await publish(request, request.app.state.publisher.replace, id, source)


@api.put(f"{_PAGES}/{{id}}/from-artifact")
async def replace_page_from_artifact(request: Request, id: str, source: ArtifactInput):
    return await publish(
        request,
        request.app.state.publisher.replace,
        id,
        ArtifactSource(source.artifact_id),
    )


@api.put(f"{_PAGES}/{{id}}/from-folder")
async def replace_page_from_folder(request: Request, id: str, source: FolderInput):
    return await publish(
        request,
        request.app.state.publisher.replace,
        id,
        FolderSource(source.folder_id),
    )


@api.delete(f"{_PAGES}/{{id}}", status_code=204)
async def delete_page(request: Request, id: str):
    state = request.app.state
    await state.run_storage(state.publisher.delete, id)
    return Response(status_code=204)


@api.get("/artifacts/api/limits")
async def limits(request: Request):
    return {
        "max_bytes": request.app.state.max_bytes,
        "pages": {
            "max_archive_bytes": MAX_ARCHIVE_BYTES,
            "max_snapshot_bytes": MAX_SNAPSHOT_BYTES,
            "max_asset_bytes": MAX_ASSET_BYTES,
            "max_files": MAX_FILES,
            "max_path_bytes": MAX_PATH_BYTES,
            "max_path_segments": MAX_PATH_SEGMENTS,
        },
    }


@api.get("/artifacts/healthz")
async def healthz():
    return {"status": "ok"}
