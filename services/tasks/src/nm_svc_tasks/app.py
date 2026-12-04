"""The guarded JSON interface for projects, tickets, docs, saved views, the tasks outbox, and the change feed."""

import logging
import re
from asyncio import to_thread
from concurrent.futures import Future
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event, Thread
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from nm_core.logging import configure_logging
from nm_core.manifest import load_manifest
from nm_core.scheduler import run_scheduler
from nm_core.web import install_guard

from . import storage
from .model import (
    ARC_STATUSES,
    MAX_INTEGER,
    PAGE_LIMIT,
    PRIORITIES,
    STATUSES,
    ArcCreate,
    ArcPatch,
    Author,
    CommentCreate,
    DocCreate,
    DocPatch,
    Label,
    ProjectCreate,
    ProjectPatch,
    TaskError,
    TicketBulkEdit,
    TicketCreate,
    TicketPatch,
    ViewCreate,
    ViewPatch,
    event_cursor,
    read_ticket_cursor,
)

logger = logging.getLogger("nm_core.tasks")
manifest = load_manifest(Path(__file__).resolve().parents[2] / "service.toml")


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging("tasks")
    await to_thread(storage.initialize)
    stop = Event()
    ready: Future[None] = Future()
    scheduler = Thread(
        target=run_scheduler,
        args=(manifest, stop),
        kwargs={"ready": ready},
        daemon=True,
    )
    scheduler.start()
    try:
        await to_thread(ready.result, timeout=10)
    except BaseException:
        stop.set()
        raise
    try:
        yield
    finally:
        stop.set()
        await to_thread(scheduler.join)


app = FastAPI(lifespan=lifespan, openapi_url=None, redirect_slashes=False)
install_guard(app)
api = APIRouter(prefix="/tasks/api")


@app.middleware("http")
async def no_store(request: Request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(TaskError)
async def task_error(request: Request, exc: TaskError):
    return JSONResponse(exc.body, status_code=exc.status)


@app.exception_handler(RequestValidationError)
async def request_error(request: Request, exc: RequestValidationError):
    details = []
    for error in exc.errors():
        field = ".".join(str(part) for part in error["loc"][1:]) or "body"
        details.append(f"{field}: {error['msg']}")
    return JSONResponse(
        {"detail": "; ".join(details), "code": "invalid_request"}, status_code=422
    )


@app.exception_handler(Exception)
async def unexpected_error(request: Request, exc: Exception):
    logger.exception("unexpected tasks request failure", exc_info=exc)
    return JSONResponse(
        {"detail": "tasks could not complete the request.", "code": "internal_error"},
        status_code=500,
        headers={"Cache-Control": "no-store"},
    )


def _author(request: Request) -> Author:
    logins = request.headers.getlist("tailscale-user-login")
    login = (logins[0] or None) if len(logins) == 1 else None
    claims = request.headers.getlist("x-neenmachine-author")
    if not claims:
        return Author(login or "local", login)
    claim = claims[0].strip()
    if len(claims) != 1 or not 1 <= len(claim) <= 100 or not claims[0].isprintable():
        raise TaskError(
            422,
            "invalid_request",
            "X-Neenmachine-Author must be a single name of 1–100 printable characters.",
        )
    return Author(claim, login)


def _choices(field, value, accepted):
    if value is None:
        return ()
    choices = tuple(dict.fromkeys(part.strip() for part in value.split(",")))
    if any(choice not in accepted for choice in choices):
        raise TaskError(
            422,
            "invalid_request",
            f"{field} must be one or more of {', '.join(accepted)}.",
        )
    return choices


Actor = Annotated[Author, Depends(_author)]
Search = Annotated[str, Query(max_length=256)]
Limit = Annotated[int, Query(ge=1, le=MAX_INTEGER)]
Offset = Annotated[int, Query(ge=0, le=MAX_INTEGER)]
Version = Annotated[int, Query(ge=1, le=MAX_INTEGER)]


@app.get("/tasks/healthz")
def healthz():
    return {"status": "ok"}


@api.get("/projects")
def projects(
    q: Search = "",
    archived: Literal["false", "true", "all"] = "false",
    limit: Limit = 50,
    offset: Offset = 0,
):
    return storage.list_projects(q, archived, limit, offset)


@api.post("/projects", status_code=201)
def create_project(payload: ProjectCreate, author: Actor):
    return storage.create_project(payload, author)


@api.get("/projects/{key}")
def project(key: str):
    return storage.get_project(key.strip().upper())


@api.patch("/projects/{key}")
def update_project(key: str, payload: ProjectPatch, author: Actor):
    return storage.update_project(key.strip().upper(), payload, author)


@api.delete("/projects/{key}", status_code=204)
def delete_project(key: str, version: Version, author: Actor):
    storage.delete_project(key.strip().upper(), version, author)
    return Response(status_code=204)


@api.get("/projects/{project_key}/arcs")
def arcs(
    project_key: str,
    status: str | None = None,
    q: Search = "",
    limit: Limit = 50,
    offset: Offset = 0,
):
    return storage.list_arcs(
        project_key.strip().upper(),
        _choices("status", status, ARC_STATUSES),
        q,
        limit,
        offset,
    )


@api.post("/projects/{project_key}/arcs", status_code=201)
def create_arc(project_key: str, payload: ArcCreate, author: Actor):
    return storage.create_arc(project_key.strip().upper(), payload, author)


@api.get("/arcs/{arc_id}")
def arc(arc_id: str):
    return storage.get_arc(arc_id.strip())


@api.patch("/arcs/{arc_id}")
def update_arc(arc_id: str, payload: ArcPatch, author: Actor):
    return storage.update_arc(arc_id.strip(), payload, author)


@api.delete("/arcs/{arc_id}", status_code=204)
def delete_arc(arc_id: str, version: Version):
    storage.delete_arc(arc_id.strip(), version)
    return Response(status_code=204)


@api.get("/tickets")
def tickets(
    project: str | None = None,
    status: str | None = None,
    priority: str | None = None,
    label: Annotated[list[Label] | None, Query(max_length=20)] = None,
    arc: str | None = None,
    q: Search = "",
    view: Literal["active", "history"] | None = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: str | None = None,
    ids: Annotated[str | None, Query(alias="id")] = None,
):
    # Refuse the removed parameter so an old tk does not loop on page 1; delete once agents reinstall tk.
    if offset is not None:
        raise TaskError(
            400,
            "offset_removed",
            "ticket lists page by cursor: reinstall tk from /tasks/cli and use --cursor.",
        )
    if arc is not None and arc != "none" and not re.fullmatch(r"[0-9a-f]{32}", arc):
        raise TaskError(
            422,
            "invalid_request",
            "arc must be a lowercase 32-character hexadecimal ID or none.",
        )
    # Which of these tickets the list holds: the /tasks change feed asks it of changed tickets.
    chosen = tuple(dict.fromkeys(ids.split(","))) if ids is not None else ()
    if len(chosen) > PAGE_LIMIT or not all(
        re.fullmatch(r"[0-9a-f]{32}", i) for i in chosen
    ):
        raise TaskError(
            422,
            "invalid_request",
            f"id must be 1 to {PAGE_LIMIT} comma-separated lowercase 32-character hexadecimal IDs.",
        )
    return storage.list_tickets(
        project.strip().upper() if project is not None else None,
        _choices("status", status, STATUSES),
        _choices("priority", priority, PRIORITIES),
        label or (),
        arc,
        q,
        view,
        read_ticket_cursor(cursor) if cursor is not None else None,
        limit,
        chosen,
    )


@api.patch("/tickets")
def bulk_edit_tickets(payload: TicketBulkEdit, author: Actor):
    return storage.bulk_edit_tickets(payload, author)


@api.post("/projects/{project_key}/tickets", status_code=201)
def create_ticket(project_key: str, payload: TicketCreate, author: Actor):
    return storage.create_ticket(project_key.strip().upper(), payload, author)


@api.get("/tickets/{key}")
def ticket(key: str):
    return storage.get_ticket(key.strip().upper())


@api.patch("/tickets/{key}")
def update_ticket(key: str, payload: TicketPatch, author: Actor):
    return storage.update_ticket(key.strip().upper(), payload, author)


@api.delete("/tickets/{key}", status_code=204)
def delete_ticket(key: str, version: Version, author: Actor):
    storage.delete_ticket(key.strip().upper(), version)
    return Response(status_code=204)


@api.get("/tickets/{key}/comments")
def comments(key: str, limit: Limit = 50, offset: Offset = 0):
    return storage.list_comments(key.strip().upper(), limit, offset)


@api.post("/tickets/{key}/comments", status_code=201)
def add_comment(key: str, payload: CommentCreate, author: Actor):
    return storage.add_comment(key.strip().upper(), payload.body, author)


@api.get("/projects/{project_key}/docs")
def docs(project_key: str, q: Search = "", limit: Limit = 50, offset: Offset = 0):
    return storage.list_docs(project_key.strip().upper(), q, limit, offset)


@api.post("/projects/{project_key}/docs", status_code=201)
def create_doc(project_key: str, payload: DocCreate, author: Actor):
    return storage.create_doc(project_key.strip().upper(), payload, author)


@api.get("/docs/{doc_id}")
def doc(doc_id: str):
    return storage.get_doc(doc_id.strip())


@api.patch("/docs/{doc_id}")
def update_doc(doc_id: str, payload: DocPatch, author: Actor):
    return storage.update_doc(doc_id.strip(), payload, author)


@api.delete("/docs/{doc_id}", status_code=204)
def delete_doc(doc_id: str, updated_at: str, author: Actor):
    storage.delete_doc(doc_id.strip(), updated_at)
    return Response(status_code=204)


@api.get("/views")
def views(q: Search = "", limit: Limit = 50, offset: Offset = 0):
    return storage.list_views(q, limit, offset)


@api.post("/views", status_code=201)
def create_view(payload: ViewCreate, author: Actor):
    return storage.create_view(payload, author)


# A view is named by its ID or its name; a name may contain '/'.
@api.get("/views/{ref:path}")
def view(ref: str):
    return storage.get_view(ref)


@api.patch("/views/{ref:path}")
def update_view(ref: str, payload: ViewPatch, author: Actor):
    return storage.update_view(ref, payload, author)


@api.delete("/views/{ref:path}", status_code=204)
def delete_view(ref: str, version: Version):
    storage.delete_view(ref, version)
    return Response(status_code=204)


# Trash without activation: DELETE routes stay hard deletes until the web restore surface ships.
@api.post("/projects/{key}/trash")
def trash_project(key: str, version: Version, author: Actor):
    return storage.trash_project(key.strip().upper(), version, author)


@api.post("/arcs/{arc_id}/trash")
def trash_arc(arc_id: str, version: Version, author: Actor):
    return storage.trash_arc(arc_id.strip(), version, author)


@api.post("/tickets/{key}/trash")
def trash_ticket(key: str, version: Version, author: Actor):
    return storage.trash_ticket(key.strip().upper(), version, author)


@api.post("/docs/{doc_id}/trash")
def trash_doc(doc_id: str, updated_at: str, author: Actor):
    return storage.trash_doc(doc_id.strip(), updated_at, author)


@api.get("/trash")
def trash(q: Search = "", limit: Limit = 50, offset: Offset = 0):
    return storage.list_trash(q, limit, offset)


@api.post("/trash/{batch_id}/restore")
def restore_trash(batch_id: str):
    return storage.restore_trash(batch_id)


@api.delete("/trash/{batch_id}", status_code=204)
def purge_trash(batch_id: str):
    storage.purge_trash_batch(batch_id)
    return Response(status_code=204)


@api.get("/events")
def events(after: str = "0", limit: Annotated[int, Query(ge=1, le=200)] = 200):
    return storage.list_events(event_cursor(after), limit)


@api.get("/changes")
def changes(
    after: str | None = None,
    limit: Annotated[int, Query(ge=1, le=PAGE_LIMIT)] = PAGE_LIMIT,
):
    return storage.list_changes(
        event_cursor(after) if after is not None else None, limit
    )


app.include_router(api)
