import logging
import os
import re
from asyncio import get_running_loop
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager, closing, contextmanager
from functools import partial
from pathlib import Path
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

from .presentation import file_headers, kind, mime_type, sanitize_name
from .storage import FolderConflict, FolderNotFound, Storage
from .upload import read_upload

_FILES = "/artifacts/api/files"
_FOLDERS = "/artifacts/api/folders"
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
    with ThreadPoolExecutor(max_workers=1) as executor:
        run = app.state.run_storage = partial(
            get_running_loop().run_in_executor, executor
        )
        stack = ExitStack()
        try:
            app.state.storage = await run(stack.enter_context, open_storage(root))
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
        name, hint, size, sha = await read_upload(
            request, file, request.app.state.max_bytes
        )
        name = sanitize_name(name)
        return artifact(
            await run(
                storage.add,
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


@api.get("/artifacts/api/limits")
async def limits(request: Request):
    return {"max_bytes": request.app.state.max_bytes}


@api.get("/artifacts/healthz")
async def healthz():
    return {"status": "ok"}
