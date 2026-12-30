import json
import logging
import os
import re
from asyncio import CancelledError, create_task, get_running_loop, shield, to_thread
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import (
    AsyncExitStack,
    ExitStack,
    asynccontextmanager,
    closing,
    contextmanager,
    suppress,
)
from functools import partial
from pathlib import Path
from threading import Event
from typing import Annotated, Literal
from unicodedata import category, normalize

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi import Path as PathParam
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from nm_core.config import data_dir
from nm_core.db import connect
from nm_core.manifest import load_manifest
from nm_core.pages import PAGES_DISPATCH, pages_origins
from nm_core.scheduler import scheduled
from nm_core.web import install_guard, request_author
from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)
from starlette.datastructures import MutableHeaders

from . import page_notes
from .delivery import deliver
from .file_response import SingleRangeFileResponse
from .page_manifest import COVER_TYPES, SERIES_KEYS
from .page_notes import InvalidNote, NoteConflict, NoteNotFound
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
    VersionConflict,
    VersionNotFound,
)
from .presentation import file_headers, kind, mime_type, sanitize_name
from .storage import (
    MAX_INT64,
    ActivityAuthor,
    FolderConflict,
    FolderNotFound,
    InvalidActivityEvent,
    Storage,
    TrashConflict,
    TrashNotFound,
    _created_at,
    list_activity_events,
    normalize_activity_author,
    validate_page_title,
)
from .upload import read_upload

_FILES = "/artifacts/api/files"
_FOLDERS = "/artifacts/api/folders"
_PAGES = "/artifacts/api/pages"
_NOTES = "/artifacts/api/page-notes"
_EVENTS = "/artifacts/api/events"
_TRASH = "/artifacts/api/trash"
MAX_CONTEXT_URL_BYTES = 2048
_FEED_CURSOR_RE = re.compile(r"0|[1-9][0-9]{0,18}", re.ASCII)
_EVENT_ID_RE = re.compile(r"[1-9][0-9]{0,18}", re.ASCII)
_LOG = logging.getLogger(__name__)
manifest = load_manifest(Path(__file__).resolve().parents[2] / "service.toml")


@contextmanager
def open_publisher(root: Path):
    with closing(connect("artifacts")) as db:
        storage = Storage(db, root)
        publisher = PagePublisher(storage)
        publisher.backfill_artifact_previews()
        publisher.reconcile_versions()
        publisher.sync_page_text()
        yield publisher


def _log_recovery_failure(job: Future):
    if (error := job.exception()) is not None:
        _LOG.error("Artifact blob recovery failed", exc_info=error)


def _scan_and_queue_recovery(
    storage: Storage, executor: ThreadPoolExecutor, stop: Event
):
    try:
        scan = storage.scan_recovery(stop)
    except Exception:  # noqa: BLE001 - maintenance failure must not stop serving
        _LOG.exception("Artifact blob recovery scan failed")
        scan = None
    if not stop.is_set():
        executor.submit(storage.recover, scan, stop).add_done_callback(
            _log_recovery_failure
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    root = Path(
        os.getenv("NM_ARTIFACTS_DIR") or data_dir() / "artifacts" / "blobs"
    ).expanduser()
    max_bytes = int(os.getenv("NM_ARTIFACTS_MAX_BYTES", str(2 * 1024**3)))
    if max_bytes < 0:
        raise ValueError("NM_ARTIFACTS_MAX_BYTES must be nonnegative")
    origins = pages_origins(os.getenv("NM_PAGES_ORIGIN", ""))
    executor = ThreadPoolExecutor(max_workers=1)
    app.state.storage_executor = executor
    run = app.state.run_storage = partial(get_running_loop().run_in_executor, executor)
    stack = ExitStack()
    cleanup = AsyncExitStack()
    cleanup.push_async_callback(to_thread, executor.shutdown, wait=True)
    cleanup.push_async_callback(run, stack.close)
    stop = Event()
    try:
        publisher = await run(stack.enter_context, open_publisher(root))
        app.state.publisher = publisher
        app.state.storage = publisher.storage
        app.state.pages_origin, app.state.app_origin = origins
        app.state.max_bytes = max_bytes
        await cleanup.enter_async_context(scheduled(manifest))
        scanner = ThreadPoolExecutor(max_workers=1)
        cleanup.push_async_callback(to_thread, scanner.shutdown, wait=True)
        scanner.submit(_scan_and_queue_recovery, publisher.storage, executor, stop)
        yield
    finally:
        # Join the scanner and scheduler before queuing close. The storage worker
        # finishes any queued recovery job before closing its own connection.
        stop.set()
        teardown = create_task(cleanup.aclose())
        cancelled = None
        while not teardown.done():
            try:
                await shield(teardown)
            except CancelledError as exc:
                # Repeated cancellation must not abandon teardown, either.
                cancelled = exc
        teardown.result()
        if cancelled is not None:
            raise cancelled


api = FastAPI(lifespan=lifespan, openapi_url=None)
install_guard(api, manifest.name)


async def app(scope, receive, send):
    if (PAGES_DISPATCH.lower().encode(), b"1") in scope.get("headers", ()):
        if scope["type"] == "http":
            await deliver(api.state, scope, receive, send)
        elif scope["type"] == "websocket":
            await send({"type": "websocket.close"})
        return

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


def artifact(row, pages_origin: str):
    url = f"{_FILES}/{row['id']}/raw"
    preview_kind = kind(row["mime"], row["name"])
    record = {
        **dict(row),
        "kind": preview_kind,
        "raw_url": url,
        "download_url": f"{url}?download=1",
    }
    if preview_kind == "html":
        record["preview_url"] = f"{pages_origin}/a/{row['id']}/"
    return record


def purge_trash():
    """Scheduler target for the 30-day purge; runs on the storage worker."""
    state = api.state
    return state.storage_executor.submit(state.storage.purge_trash).result()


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


@api.delete(f"{_FOLDERS}/{{id}}")
async def trash_folder(request: Request, id: str):
    return trash_entry(
        await request.app.state.run_storage(request.app.state.storage.trash_folder, id)
    )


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
            ),
            request.app.state.pages_origin,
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
    exclude: str | None = None,
    publishable: Literal["1"] | None = None,
    include_total: Annotated[
        Literal["0"] | None,
        Query(description="Pass 0 to skip counting; total is null."),
    ] = None,
):
    rows, total, folders, path = await request.app.state.run_storage(
        request.app.state.storage.list,
        q,
        limit,
        offset,
        folder,
        everywhere == "1",
        exclude,
        publishable == "1",
        include_total != "0",
    )
    return {
        "folders": folders,
        "items": [artifact(row, request.app.state.pages_origin) for row in rows],
        "path": path,
        "total": total,
        "limit": limit,
        "offset": offset,
    }


# Before /files/{id}, which would take "feed" as an id.
@api.get(f"{_FILES}/feed")
async def file_feed(
    request: Request,
    exclude: str,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    """Activity's upload poll: the listing's items with exclude and include_total=0, cheaply."""
    rows = await request.app.state.run_storage(
        request.app.state.storage.feed, exclude, limit, offset
    )
    return {
        "items": [artifact(row, request.app.state.pages_origin) for row in rows],
        "limit": limit,
        "offset": offset,
    }


@api.get(f"{_FILES}/{{id}}")
async def get_file(request: Request, id: str):
    row = await request.app.state.run_storage(request.app.state.storage.get, id)
    if row is None:
        raise HTTPException(404, "Artifact not found")
    return artifact(row, request.app.state.pages_origin)


class FileMove(BaseModel):
    folder_id: FolderId | None


@api.patch(f"{_FILES}/{{id}}")
async def move_file(request: Request, id: str, move: FileMove):
    row = await request.app.state.run_storage(
        request.app.state.storage.move_file, id, move.folder_id
    )
    if row is None:
        raise HTTPException(404, "Artifact not found")
    return artifact(row, request.app.state.pages_origin)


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
    return SingleRangeFileResponse(
        path,
        stat_result=info,
        headers={
            **file_headers(row["mime"], row["name"], download == "1"),
            # An id's bytes, name and type never change, so the browser may keep them.
            "Cache-Control": "private, max-age=31536000, immutable",
        },
    )


@api.delete(f"{_FILES}/{{id}}")
async def trash_file(request: Request, id: str):
    entry = await request.app.state.run_storage(
        request.app.state.storage.trash_file, id
    )
    if entry is None:
        raise HTTPException(404, "Artifact not found")
    return trash_entry(entry)


def trash_entry(entry):
    mime = entry.pop("mime")
    if entry["root_type"] == "file":
        entry["kind"] = kind(mime, entry["name"])
    return entry


@api.exception_handler(TrashNotFound)
async def trash_not_found(request: Request, exc: TrashNotFound):
    return JSONResponse({"detail": "Not in Trash"}, 404)


@api.exception_handler(TrashConflict)
async def trash_conflict(request: Request, exc: TrashConflict):
    return JSONResponse({"detail": str(exc)}, 409)


@api.get(_TRASH)
async def list_trash(
    request: Request,
    q: Annotated[str, Query(max_length=4096)] = "",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    rows, total = await request.app.state.run_storage(
        request.app.state.storage.trash, q, limit, offset
    )
    return {
        "items": [trash_entry(row) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@api.post(f"{_TRASH}/{{id}}/restore")
async def restore(request: Request, id: str):
    return await request.app.state.run_storage(request.app.state.storage.restore, id)


@api.delete(f"{_TRASH}/{{id}}", status_code=204)
async def purge(request: Request, id: str):
    await request.app.state.run_storage(request.app.state.storage.purge, id)
    return Response(status_code=204)


@api.exception_handler(InvalidBundle)
async def invalid_bundle(request: Request, exc: InvalidBundle):
    return JSONResponse({"detail": str(exc)}, 422)


@api.exception_handler(InvalidActivityEvent)
async def invalid_activity_event(request: Request, exc: InvalidActivityEvent):
    return JSONResponse({"detail": str(exc)}, 422)


@api.exception_handler(ArtifactNotFound)
async def source_not_found(request: Request, exc: ArtifactNotFound):
    return JSONResponse({"detail": "Artifact not found"}, 404)


@api.exception_handler(PageNotFound)
async def page_not_found(request: Request, exc: PageNotFound):
    return JSONResponse({"detail": "Page not found"}, 404)


@api.exception_handler(VersionNotFound)
async def version_not_found(request: Request, exc: VersionNotFound):
    return JSONResponse({"detail": "Version not found"}, 404)


@api.exception_handler(VersionConflict)
async def version_conflict(request: Request, exc: VersionConflict):
    return JSONResponse({"detail": str(exc)}, 409)


def validate_note(note: str) -> str:
    note = note.strip()
    if not 1 <= len(note) <= 500 or any(
        category(char) in {"Cc", "Cf", "Cs"} for char in note
    ):
        raise ValueError("Use 1–500 characters without control characters")
    return note


Note = Annotated[str, AfterValidator(validate_note)]
PageTitle = Annotated[str, AfterValidator(validate_page_title)]
VersionNumber = Annotated[int, PathParam(ge=1, le=2**31 - 1)]
IfCurrent = Annotated[int | None, Query(ge=1, le=2**31 - 1)]


def published_by(request: Request) -> str | None:
    """Who makes a version: the author claim, else the Serve login, else nobody."""
    try:
        claim, login = request_author(request)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return claim or login


def page_author(request: Request) -> ActivityAuthor | None:
    """Who makes a page or note activity event: validated author object or None."""
    try:
        claim, login = request_author(request)
        if claim is None and login is None:
            return None
        return normalize_activity_author(ActivityAuthor(claim or login, login))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


Author = Annotated[str | None, Depends(published_by)]
EventAuthor = Annotated[ActivityAuthor | None, Depends(page_author)]


class ArtifactInput(BaseModel, extra="forbid"):
    artifact_id: str


class FolderInput(BaseModel, extra="forbid"):
    folder_id: str


class ArtifactCreate(ArtifactInput):
    title: PageTitle | None = None


class FolderPageCreate(FolderInput):
    title: PageTitle | None = None


class ArtifactReplace(ArtifactInput):
    note: Note | None = None


class FolderReplace(FolderInput):
    note: Note | None = None


class VersionRestore(BaseModel, extra="forbid", strict=True):
    note: Note | None = None
    # The version the caller saw as current; a stale undo or tab gets 409 instead of a new version.
    if_current: Annotated[int, Field(ge=1, le=2**31 - 1)] | None = None


BridgeId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
MAX_PROGRESS_BYTES = 1024


class PageProgress(BaseModel, extra="forbid", strict=True):
    """What a kit page reported to its reader (nm-bridge): video times by element id, and the current section."""

    media: Annotated[
        dict[BridgeId, Annotated[float, Field(ge=0, le=86400, allow_inf_nan=False)]],
        Field(max_length=8),
    ]
    section: BridgeId | None

    def canonical(self):
        return json.dumps(self.model_dump(), separators=(",", ":"), sort_keys=True)

    @model_validator(mode="after")
    def fits(self):
        if len(self.canonical().encode()) > MAX_PROGRESS_BYTES:
            raise ValueError(f"progress is over {MAX_PROGRESS_BYTES} bytes")
        return self


class PageStateChange(BaseModel, extra="forbid", strict=True):
    """Exactly one key per request; a later key joins as another optional field."""

    opened: bool | None = None
    done: bool | None = None
    progress: PageProgress | None = None

    @model_validator(mode="after")
    def one_key(self):
        sent = self.model_dump(exclude_unset=True)
        if len(sent) != 1 or None in sent.values() or self.opened is False:
            raise ValueError("send exactly one of: opened (true), done, progress")
        return self


def validate_note_body(body: str) -> str:
    """Plain text: newlines and tabs kept, invisible format characters from a paste dropped."""
    if any(category(char) == "Cs" for char in body):
        raise ValueError("Use valid Unicode text")
    body = body.replace("\r\n", "\n").replace("\r", "\n")
    body = "".join(char for char in body if category(char) != "Cf").strip()
    if not 1 <= len(body) <= 4000 or any(
        category(char) == "Cc" and char not in "\n\t" for char in body
    ):
        raise ValueError(
            "Use 1–4,000 characters without control characters other than newline and tab"
        )
    return body


NoteBody = Annotated[str, AfterValidator(validate_note_body)]
NoteId = Annotated[int, PathParam(ge=1, le=2**63 - 1)]
PageVersion = Annotated[int, Field(ge=1, le=2**31 - 1)]


class NoteCreate(BaseModel, extra="forbid", strict=True):
    """A reader note; section and media are the ids the reader got through nm-bridge."""

    page_id: Annotated[str, Field(min_length=1, max_length=64)]
    body: NoteBody
    version: PageVersion | None = None
    section: BridgeId | None = None
    media: BridgeId | None = None
    # Checked even when left out, so the 422 names media and at, not the whole body.
    at: Annotated[
        Annotated[float, Field(ge=0, le=86400, allow_inf_nan=False)] | None,
        Field(validate_default=True),
    ] = None

    @field_validator("at")
    @classmethod
    def media_at(cls, at, info: ValidationInfo):
        # A media that failed its own check is not in info.data: its error already names it.
        if "media" in info.data and (info.data["media"] is None) != (at is None):
            raise ValueError("send media and at together")
        return None if at is None else round(at, 1)


class NoteChange(BaseModel, extra="forbid", strict=True):
    """resolved true (optionally fixed in version) or false; page makes a wrong note id a 409."""

    resolved: bool
    version: PageVersion | None = None
    page: Annotated[str, Field(min_length=1, max_length=64)] | None = None

    @model_validator(mode="after")
    def version_resolves(self):
        if self.version is not None and not self.resolved:
            raise ValueError("version only goes with resolved true")
        return self


def page_cover_url(row) -> str | None:
    cover_path, cover_sha = row["cover_path"], row["cover_sha256"]
    if not cover_path or not cover_sha:
        return None
    # The digest changes with the bytes, so a replaced cover gets a fresh cached URL.
    return f"{_PAGES}/{row['id']}/cover?v={cover_sha[:16]}"


def bounded_cover_url(url: str | None) -> str | None:
    if url is None:
        return None
    return url if len(url.encode("utf-8")) <= MAX_CONTEXT_URL_BYTES else None


def page_facts(request, row):
    facts = dict(row)
    facts.pop("cover_path")
    facts.pop("cover_sha256")
    series = {key: facts.pop(f"series_{key}") for key in SERIES_KEYS}
    return facts | {
        "series": series if series["slug"] else None,
        "url": f"{request.app.state.pages_origin}/p/{row['id']}/",
        "tags": json.loads(facts.pop("tags_json") or "[]"),
        "progress": json.loads(facts.pop("progress_json") or "null"),
        "cover_url": page_cover_url(row),
    }


def page_context_summary(request: Request, row) -> dict:
    series = {key: row[f"series_{key}"] for key in SERIES_KEYS}
    return {
        "id": row["id"],
        "title": row["title"],
        "subtitle": row["subtitle"],
        "kind": row["kind"],
        "cover_url": bounded_cover_url(page_cover_url(row)),
        "tags": json.loads(row["tags_json"] or "[]"),
        "duration_sec": row["duration_sec"],
        "reading_time_min": row["reading_time_min"],
        "author": row["author"],
        "series": series if series["slug"] else None,
        "version": row["version"],
        "updated_at": row["updated_at"],
        "url": f"{request.app.state.pages_origin}/p/{row['id']}/",
    }


def page_event_change(event: dict, note_row) -> dict:
    kind_ = event["kind"]
    meta = event["metadata"]
    if kind_ == "page_published":
        return {
            "type": "published",
            "version": meta["version"],
            "object_title": meta["object_title"],
        }
    if kind_ == "page_updated":
        return {
            "type": "updated",
            "version": meta["version"],
            "object_title": meta["object_title"],
        }
    if kind_ == "page_restored":
        return {
            "type": "restored",
            "version": meta["version"],
            "restored_from": meta["restored_from"],
            "object_title": meta["object_title"],
        }
    if kind_ == "page_noted":
        live = note_row is not None
        return {
            "type": "noted",
            "version": meta["version"],
            "object_title": meta["object_title"],
            "note_id": meta["note_id"],
            "body": meta["body"],
            "live": live,
            "resolved": (note_row["resolved_at"] is not None) if live else None,
        }
    raise ValueError(f"unknown page event kind: {kind_!r}")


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
async def create_page(request: Request, by: EventAuthor):
    async with page_upload(request, text_field=b"title") as (source, title):
        if title is not None:
            try:
                title = validate_page_title(title)
            except ValueError as exc:
                raise HTTPException(422, f"title: {exc}") from None
        return await publish(
            request,
            request.app.state.publisher.create,
            source,
            title,
            by,
        )


@api.post(f"{_PAGES}/from-artifact", status_code=201)
async def create_page_from_artifact(
    request: Request, source: ArtifactCreate, by: EventAuthor
):
    return await publish(
        request,
        request.app.state.publisher.create,
        ArtifactSource(source.artifact_id),
        source.title,
        by,
    )


@api.post(f"{_PAGES}/from-folder", status_code=201)
async def create_page_from_folder(
    request: Request, source: FolderPageCreate, by: EventAuthor
):
    return await publish(
        request,
        request.app.state.publisher.create,
        FolderSource(source.folder_id),
        source.title,
        by,
    )


@api.get(_PAGES)
async def list_pages(request: Request, q: Annotated[str, Query(max_length=200)] = ""):
    """Every page; with q, the best text matches, each with its match (no token either way)."""
    state = request.app.state
    if not q.strip():
        return [
            page_facts(request, row)
            for row in await state.run_storage(state.publisher.list)
        ]
    return [
        page_facts(request, row) | {"match": match}
        for row, match in await state.run_storage(state.publisher.search, q)
    ]


@api.get(f"{_PAGES}/{{id}}")
async def get_page(request: Request, id: str):
    state = request.app.state
    return page_facts(request, await state.run_storage(state.publisher.get, id))


async def pin_cover(request: Request, id: str):
    state = request.app.state
    stack = ExitStack()
    try:
        try:
            pinned = await state.run_storage(
                stack.enter_context, state.publisher.open_cover(id)
            )
        except OSError:
            _LOG.exception("Cannot read cover blob for page %s", id)
            raise HTTPException(500, "Cover blob unavailable") from None
        if pinned is None:
            raise HTTPException(404, "Cover not found")
        yield pinned
    finally:
        await state.run_storage(stack.close)


@api.api_route(f"{_PAGES}/{{id}}/cover", methods=["GET", "HEAD"])
async def page_cover(pinned: Annotated[tuple, Depends(pin_cover, scope="request")]):
    row, path, info = pinned
    return SingleRangeFileResponse(
        path,
        stat_result=info,
        media_type=COVER_TYPES[Path(row["path"]).suffix.lower()],
        headers={
            "Content-Security-Policy": "sandbox",
            "X-Content-Type-Options": "nosniff",
            "ETag": f'"{row["sha256"]}"',
            "Cache-Control": "private, max-age=86400",
        },
    )


@api.patch(f"{_PAGES}/{{id}}")
async def update_page_state(request: Request, id: str, change: PageStateChange):
    now = _created_at()
    if change.opened:
        state = {"last_opened_at": now}
    elif change.progress is not None:
        state = {"progress_json": change.progress.canonical()}
    else:
        state = {"done_at": now if change.done else None}
    publisher = request.app.state.publisher
    return page_facts(
        request, await request.app.state.run_storage(publisher.set_state, id, state)
    )


@api.put(f"{_PAGES}/{{id}}")
async def replace_page(
    request: Request, id: str, by: EventAuthor, if_current: IfCurrent = None
):
    async with page_upload(request, text_field=b"note") as (source, note):
        if note is not None:
            try:
                note = validate_note(note)
            except ValueError as exc:
                raise HTTPException(422, f"note: {exc}") from None
        return await publish(
            request,
            request.app.state.publisher.replace,
            id,
            source,
            note,
            by,
            if_current,
        )


@api.put(f"{_PAGES}/{{id}}/from-artifact")
async def replace_page_from_artifact(
    request: Request,
    id: str,
    source: ArtifactReplace,
    by: EventAuthor,
    if_current: IfCurrent = None,
):
    return await publish(
        request,
        request.app.state.publisher.replace,
        id,
        ArtifactSource(source.artifact_id),
        source.note,
        by,
        if_current,
    )


@api.put(f"{_PAGES}/{{id}}/from-folder")
async def replace_page_from_folder(
    request: Request,
    id: str,
    source: FolderReplace,
    by: EventAuthor,
    if_current: IfCurrent = None,
):
    return await publish(
        request,
        request.app.state.publisher.replace,
        id,
        FolderSource(source.folder_id),
        source.note,
        by,
        if_current,
    )


@api.get(f"{_PAGES}/{{id}}/versions")
async def list_versions(request: Request, id: str):
    state = request.app.state
    return [
        dict(row) | {"current": bool(row["current"])}
        for row in await state.run_storage(state.publisher.versions, id)
    ]


@api.get(f"{_PAGES}/{{id}}/versions/{{version}}/view")
async def view_version(request: Request, id: str, version: VersionNumber):
    """The one place a non-current token leaves the server, in a Location header only."""
    state = request.app.state
    token = await state.run_storage(state.publisher.version_token, id, version)
    return RedirectResponse(
        f"{state.pages_origin}/s/{token}/",
        302,
        headers={"Cache-Control": "no-store"},
    )


@api.post(f"{_PAGES}/{{id}}/versions/{{version}}/restore")
async def restore_version(
    request: Request,
    id: str,
    version: VersionNumber,
    by: EventAuthor,
    body: VersionRestore | None = None,
):
    body = body or VersionRestore()
    state = request.app.state
    row = await state.run_storage(
        state.publisher.restore, id, version, body.note, by, body.if_current
    )
    return page_facts(request, row)


@api.delete(f"{_PAGES}/{{id}}/versions/{{version}}", status_code=204)
async def delete_version(request: Request, id: str, version: VersionNumber):
    state = request.app.state
    await state.run_storage(state.publisher.delete_version, id, version)
    return Response(status_code=204)


@api.delete(f"{_PAGES}/{{id}}", status_code=204)
async def delete_page(request: Request, id: str):
    state = request.app.state
    await state.run_storage(state.publisher.delete, id)
    return Response(status_code=204)


@api.exception_handler(NoteNotFound)
async def note_not_found(request: Request, exc: NoteNotFound):
    return JSONResponse({"detail": "Note not found"}, 404)


@api.exception_handler(NoteConflict)
async def note_conflict(request: Request, exc: NoteConflict):
    return JSONResponse({"detail": str(exc)}, 409)


@api.exception_handler(InvalidNote)
async def invalid_note(request: Request, exc: InvalidNote):
    return JSONResponse({"detail": str(exc)}, 422)


def note_facts(request, note):
    return note | {"page_url": f"{request.app.state.pages_origin}/p/{note['page_id']}/"}


@api.get(_NOTES)
async def list_page_notes(
    request: Request,
    after: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
    page: str | None = None,
    open: bool = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
):
    """Notes after the cursor, oldest first; agents keep next_after for the next call."""
    state = request.app.state
    feed = await state.run_storage(
        page_notes.list_notes, state.storage.db, after, page, open, limit
    )
    return feed | {"notes": [note_facts(request, note) for note in feed["notes"]]}


@api.post(_NOTES, status_code=201)
async def add_page_note(request: Request, note: NoteCreate, by: EventAuthor):
    state = request.app.state
    row = await state.run_storage(
        page_notes.add,
        state.storage.db,
        note.page_id,
        note.version,
        note.section,
        note.media,
        note.at,
        note.body,
        by,
    )
    return note_facts(request, row)


@api.patch(f"{_NOTES}/{{n}}")
async def change_page_note(request: Request, n: NoteId, change: NoteChange, by: Author):
    state = request.app.state
    db = state.storage.db
    if change.resolved:
        row = await state.run_storage(
            page_notes.resolve, db, n, change.version, by, change.page
        )
    else:
        row = await state.run_storage(page_notes.reopen, db, n, change.page)
    return note_facts(request, row)


@api.delete(f"{_NOTES}/{{n}}", status_code=204)
async def delete_page_note(request: Request, n: NoteId):
    state = request.app.state
    await state.run_storage(page_notes.delete, state.storage.db, n)
    return Response(status_code=204)


def parse_events_cursor(after: str) -> int:
    if _FEED_CURSOR_RE.fullmatch(after):
        value = int(after)
        if value <= MAX_INT64:
            return value
    raise HTTPException(422, f"after: use canonical integer from 0 to {MAX_INT64}")


@api.get(_EVENTS)
async def list_events(
    request: Request,
    response: Response,
    after: str = "0",
    limit: Annotated[int, Query(ge=1, le=200)] = 200,
):
    cursor = parse_events_cursor(after)
    response.headers["Cache-Control"] = "no-store"
    state = request.app.state
    return await state.run_storage(
        list_activity_events, state.storage.db, cursor, limit
    )


@api.get(f"{_EVENTS}/{{id}}/context")
async def event_context(request: Request, response: Response, id: str):
    # Caddy always sets X-Forwarded-Host. Only direct loopback service callers use this read.
    if "x-forwarded-host" in request.headers or not (
        _EVENT_ID_RE.fullmatch(id) and int(id) <= MAX_INT64
    ):
        raise HTTPException(404, "Event not found")
    state = request.app.state
    found = await state.run_storage(state.publisher.event_context, int(id))
    if found is None:
        raise HTTPException(404, "Event not found")
    event, page, note_row = found
    response.headers["Cache-Control"] = "no-store"
    if page is None:
        return {
            "type": "page_revoked",
            "event": event,
            "page": None,
            "change": page_event_change(event, None),
        }
    return {
        "type": "page_live",
        "event": event,
        "page": page_context_summary(request, page),
        "change": page_event_change(event, note_row),
    }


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
