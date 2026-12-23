"""HTTP validation and authentication for the relay."""

import asyncio
import os
import re
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from nm_core.db import DatabaseBusy
from nm_core.web import install_guard
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .store import CAPABILITIES, RelayError, Store, digest
from .stream import EventStream, Notifier

ID = r"[0-9a-f]{32}"
SECRET = r"[A-Za-z0-9_-]{43}"
SLUG = r"[a-z0-9]+(?:-[a-z0-9]+)*"
PROJECT = r"[A-Za-z0-9_.-]{1,128}"
NAME = r"[A-Za-z0-9_-]{1,32}"
MAX_CURSOR = 2**63 - 1
MAX_REQUEST = 70 * 1024
Id = Annotated[str, Field(pattern=f"^{ID}$")]


def invalid():
    return RelayError(422, "invalid_request")


def canonical_address(value):
    parts = value.split("/")
    return (
        len(parts) == 3
        and len(parts[0]) <= 32
        and re.fullmatch(SLUG, parts[0])
        and re.fullmatch(PROJECT, parts[1])
        and parts[1] not in {".", ".."}
        and re.fullmatch(NAME, parts[2])
    )


class Payload(BaseModel):
    model_config = ConfigDict(strict=True)


class Enrollment(Payload):
    slug: str = Field(max_length=32, pattern=f"^{SLUG}$")
    token: str = Field(repr=False)


class Join(Payload):
    project_id: str = Field(pattern=f"^{PROJECT}$")
    session_id: Id
    name: str = Field(pattern=f"^{NAME}$")
    capabilities: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        default_factory=list, max_length=16
    )

    @field_validator("capabilities")
    @classmethod
    def valid_capabilities(cls, value):
        if any(not name.isascii() for name in value) or value != sorted(set(value)):
            raise ValueError("invalid capabilities")
        return value

    @field_validator("project_id")
    @classmethod
    def valid_project(cls, value):
        if value in {".", ".."}:
            raise ValueError("invalid project")
        return value


class Send(Payload):
    model_config = ConfigDict(hide_input_in_errors=True, val_json_bytes="utf8")

    id: Id
    to: str
    kind: Literal["bug_report", "change_request", "question", "info", "reply"]
    title: str = Field(min_length=1, max_length=200)
    body: str
    in_reply_to: Id | None = None
    # Strict JSON validation accepts only strings for bytes and encodes them as UTF-8.
    authority_envelope: bytes | None = Field(default=None, repr=False)

    @field_validator("to")
    @classmethod
    def valid_address(cls, value):
        if not canonical_address(value):
            raise ValueError("invalid address")
        return value

    @field_validator("body")
    @classmethod
    def valid_body(cls, value):
        if len(value.encode("utf-8")) > 64 * 1024:
            raise ValueError("body too long")
        return value

    @field_validator("authority_envelope")
    @classmethod
    def valid_authority_envelope(cls, value):
        # The omitted default skips validation; an explicit null is invalid.
        if value is None or not 1 <= len(value) <= 8192:
            raise ValueError("invalid authority envelope")
        return value


class Ack(Payload):
    cursor: int = Field(ge=0, le=MAX_CURSOR)


def body(model):
    async def parse(request: Request):
        payload = bytearray()
        async for chunk in request.stream():
            if len(payload) + len(chunk) > MAX_REQUEST:
                raise RelayError(413, "request_too_large")
            payload.extend(chunk)
        try:
            return model.model_validate_json(payload)
        except ValidationError:
            # Validation errors include input values, including enrollment tokens.
            raise invalid() from None

    return parse


def bearer(request: Request):
    headers = request.headers.getlist("authorization")
    if len(headers) != 1:
        raise RelayError(401, "unauthorized")
    match = re.fullmatch(rf"(?i:Bearer) ({SECRET})", headers[0])
    if not match:
        raise RelayError(401, "unauthorized")
    return digest(match[1])


def idempotency_key(request: Request):
    value = single(request.headers, "idempotency-key")
    if value is None:
        return None
    if not re.fullmatch(ID, value):
        raise invalid()
    return value


Bearer = Annotated[bytes, Depends(bearer)]
IdempotencyKey = Annotated[str | None, Depends(idempotency_key)]
EnrollmentBody = Annotated[Enrollment, Depends(body(Enrollment))]
JoinBody = Annotated[Join, Depends(body(Join))]
SendBody = Annotated[Send, Depends(body(Send))]
AckBody = Annotated[Ack, Depends(body(Ack))]


def admin_identity(request: Request):
    login = os.getenv("NM_RELAY_ADMIN_LOGIN")
    if not login or request.headers.getlist("tailscale-user-login") != [login]:
        raise RelayError(403, "forbidden")


def decimal(value):
    if not re.fullmatch(r"[0-9]{1,19}", value) or int(value) > MAX_CURSOR:
        raise invalid()
    return int(value)


def single(values, key, default=None):
    found = values.getlist(key)
    if len(found) > 1:
        raise invalid()
    return found[0] if found else default


def page(request, *, addresses=False):
    limit = decimal(single(request.query_params, "limit", "50"))
    if not 1 <= limit <= 200:
        raise invalid()
    cursor = single(request.query_params, "cursor")
    if addresses:
        if cursor is not None and not canonical_address(cursor):
            raise invalid()
        return limit, cursor or ""
    return limit, decimal(cursor) if cursor is not None else None


def path_id(id):
    if not re.fullmatch(ID, id):
        raise invalid()
    return id


class NoStoreJSON(JSONResponse):
    def __init__(self, content, status_code=200, headers=None, **kwargs):
        super().__init__(
            content,
            status_code,
            {"Cache-Control": "no-store", **(headers or {})},
            **kwargs,
        )


def create_app(store=None):
    if store is None:
        store = Store()

    @asynccontextmanager
    async def lifespan(app):
        await asyncio.to_thread(store.initialize)
        app.state.notifier = Notifier()
        try:
            yield
        finally:
            app.state.notifier.close()

    app = FastAPI(
        lifespan=lifespan,
        openapi_url=None,
        default_response_class=NoStoreJSON,
        redirect_slashes=False,
    )
    install_guard(app, "relay")
    api = APIRouter(prefix="/relay/api")
    admin = APIRouter(prefix="/admin", dependencies=[Depends(admin_identity)])

    @app.exception_handler(RelayError)
    async def on_error(_request, exc):
        return NoStoreJSON({"code": exc.code}, status_code=exc.status)

    @app.exception_handler(DatabaseBusy)
    async def on_busy(_request, _exc):
        # Relay clients retry on exactly {"code": "busy"}; keep the relay error shape.
        return NoStoreJSON(
            {"code": "busy"}, status_code=503, headers={"Retry-After": "1"}
        )

    @app.get("/relay/healthz")
    def healthz():
        return {"status": "ok", "capabilities": sorted(CAPABILITIES)}

    @admin.post("/enrollment-tokens", status_code=201)
    def create_token():
        return store.create_token()

    @admin.delete("/enrollment-tokens/{id}")
    def revoke_token(id: str):
        store.revoke_token(path_id(id))
        return {"ok": True}

    @admin.delete("/machines/{id}")
    async def revoke_machine(id: str):
        return await app.state.notifier.terminal_write(
            store.revoke_machine, path_id(id)
        )

    @admin.get("/enrollment-tokens")
    def tokens(request: Request):
        return store.list_admin("tokens", *page(request))

    @admin.get("/machines")
    def machines(request: Request):
        return store.list_admin("machines", *page(request))

    @admin.get("/joins")
    def joins(request: Request):
        return store.list_admin("joins", *page(request))

    @admin.get("/messages")
    def messages(request: Request):
        return store.list_admin("messages", *page(request))

    @api.post("/enroll", status_code=201)
    def enroll(payload: EnrollmentBody):
        if not re.fullmatch(SECRET, payload.token):
            raise RelayError(401, "unauthorized")
        return store.enroll(payload.slug, digest(payload.token))

    @api.post("/join", status_code=201)
    async def join(secret: Bearer, payload: JoinBody):
        return await app.state.notifier.terminal_write(
            store.join, secret, **payload.model_dump()
        )

    @api.post("/renew")
    def renew(secret: Bearer):
        return store.renew(secret)

    @api.post("/leave")
    async def leave(secret: Bearer):
        return await app.state.notifier.terminal_write(store.leave, secret)

    @api.get("/addresses")
    def addresses(request: Request, secret: Bearer):
        return store.list_addresses(secret, *page(request, addresses=True))

    @api.post("/send", status_code=201)
    def send(
        response: Response,
        secret: Bearer,
        key: IdempotencyKey,
        payload: SendBody,
    ):
        recipient, status, message = store.send(
            secret, **payload.model_dump(), idempotency_key=key
        )
        response.status_code = status
        if recipient is not None:
            app.state.notifier.notify(recipient)
        return message

    @api.post("/ack")
    def ack(secret: Bearer, payload: AckBody):
        return store.ack(secret, payload.cursor)

    @api.get("/stream")
    def stream(request: Request, secret: Bearer):
        after = single(request.query_params, "after")
        if after is None:
            after = single(request.headers, "last-event-id", "0")
        decimal(after)  # Only the durable ack controls replay.
        join_id, recipient = store.stream_join(secret)
        return EventStream(
            app.state.notifier.events(store, secret, recipient, join_id),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store"},
        )

    api.include_router(admin)
    app.include_router(api)
    return app


app = create_app()
