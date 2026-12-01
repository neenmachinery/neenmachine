import os
from contextlib import asynccontextmanager, closing
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from nm_core.config import data_dir
from nm_core.db import connect
from nm_core.web import install_guard

from .presentation import kind, mime_type, raw_headers, sanitize_name
from .storage import Storage
from .upload import read_upload

_FILES = "/artifacts/api/files"


@asynccontextmanager
async def lifespan(app: FastAPI):
    root = Path(
        os.getenv("NM_ARTIFACTS_DIR") or data_dir() / "artifacts" / "blobs"
    ).expanduser()
    max_bytes = int(os.getenv("NM_ARTIFACTS_MAX_BYTES", str(2 * 1024**3)))
    if max_bytes < 0:
        raise ValueError("NM_ARTIFACTS_MAX_BYTES must be nonnegative")
    root.mkdir(parents=True, exist_ok=True)
    with closing(connect("artifacts")) as db:
        app.state.storage = Storage(db, root)
        app.state.max_bytes = max_bytes
        yield


app = FastAPI(lifespan=lifespan, openapi_url=None)
install_guard(app)


def artifact(row):
    url = f"{_FILES}/{row['id']}/raw"
    return {
        **dict(row),
        "kind": kind(row["mime"]),
        "raw_url": url,
        "download_url": f"{url}?download=1",
    }


def find(storage: Storage, id: str):
    row = storage.get(id)
    if row is None:
        raise HTTPException(404, "Artifact not found")
    return row


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    error = exc.errors()[0]
    return JSONResponse({"detail": f"{error['loc'][-1]}: {error['msg']}"}, 422)


@app.post(_FILES, status_code=201)
async def upload(request: Request):
    storage = request.app.state.storage
    with NamedTemporaryFile(dir=storage.root, prefix=".upload-", delete=False) as file:
        temp = Path(file.name)
        try:
            name, hint, size, sha = await read_upload(
                request, file, request.app.state.max_bytes
            )
            file.close()
            name = sanitize_name(name)
            return artifact(storage.add(temp, name, mime_type(name, hint), size, sha))
        finally:
            temp.unlink(missing_ok=True)


@app.get(_FILES)
async def list_files(
    request: Request,
    q: str = "",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    rows, total = request.app.state.storage.list(q, limit, offset)
    return {
        "items": [artifact(row) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@app.get(f"{_FILES}/{{id}}")
async def get_file(request: Request, id: str):
    return artifact(find(request.app.state.storage, id))


class RawFileResponse(FileResponse):
    def __init__(self, storage: Storage, row, download: bool):
        sha = row["sha256"]
        self._pin = storage.pin_blob(sha)
        super().__init__(
            storage.blob_path(sha),
            headers=raw_headers(row["mime"], row["name"], download),
        )

    async def __call__(self, scope, receive, send):
        range_error = False

        async def send_raw(message):
            nonlocal range_error
            if message["type"] == "http.response.start" and message["status"] in (
                400,
                416,
            ):
                # FileResponse's range errors omit the file headers and use plain text.
                range_error = True
                status = message["status"]
                headers = {
                    key: self.headers[key]
                    for key in (
                        "Content-Security-Policy",
                        "X-Content-Type-Options",
                        "Accept-Ranges",
                    )
                }
                for key, value in message["headers"]:
                    if key == b"content-range":
                        headers["Content-Range"] = value.decode("ascii")
                detail = (
                    "Malformed Range header"
                    if status == 400
                    else "Range not satisfiable"
                )
                await JSONResponse({"detail": detail}, status, headers=headers)(
                    scope, receive, send
                )
            elif not range_error:
                await send(message)

        with self._pin:
            await super().__call__(scope, receive, send_raw)


@app.get(f"{_FILES}/{{id}}/raw")
async def raw(request: Request, id: str, download: str = ""):
    storage = request.app.state.storage
    return RawFileResponse(storage, find(storage, id), download == "1")


@app.delete(f"{_FILES}/{{id}}", status_code=204)
async def delete(request: Request, id: str):
    storage = request.app.state.storage
    storage.delete(find(storage, id))
    return Response(status_code=204)


@app.get("/artifacts/api/limits")
async def limits(request: Request):
    return {"max_bytes": request.app.state.max_bytes}


@app.get("/artifacts/healthz")
async def healthz():
    return {"status": "ok"}
