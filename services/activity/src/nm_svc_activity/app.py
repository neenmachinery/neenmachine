import json
from asyncio import to_thread
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import JSONResponse, StreamingResponse
from nm_core.manifest import load_manifest
from nm_core.redaction import redact_secrets
from nm_core.scheduler import scheduled
from nm_core.web import REPO_ROOT, install_guard
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from . import detail, image, linear, store, webhooks
from .model import INGEST_KINDS, KINDS, Event, utc_timestamp

KNOWN_KINDS = frozenset(
    kind for kinds in (*KINDS.values(), *INGEST_KINDS.values()) for kind in kinds
)
CURSOR = r"^[1-9][0-9]{0,18}$"
MAX_EXTRA_BYTES = 4096

manifest = load_manifest(Path(__file__).resolve().parents[2] / "service.toml")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await to_thread(store.initialize)
    # A failed bind (None) is logged and leaves the API and the polls running.
    server = await webhooks.serve(webhooks.listener())
    try:
        async with scheduled(manifest):
            yield
    finally:
        if server is not None:
            server.close()
            server.close_clients()
            await server.wait_closed()


app = FastAPI(lifespan=lifespan, openapi_url=None)
install_guard(app, manifest.name)


@app.get(f"{manifest.route}/api/events")
def events(
    response: Response,
    source: str | None = None,
    kind: str | None = None,
    q: str | None = None,
    before: str | None = Query(None, pattern=CURSOR),
    after: str | None = Query(None, pattern=r"^0$|" + CURSOR),
    limit: int = Query(50, ge=1, le=200),
):
    if before is not None and after is not None:
        raise HTTPException(422, "use either before or after, not both")
    event_id = int(before) if before is not None else None
    after_id = int(after) if after is not None else None
    if max(event_id or 0, after_id or 0) > 2**63 - 1:
        raise HTTPException(422, "invalid activity cursor")
    kinds = {value.strip() for value in kind.split(",")} if kind else set()
    if not kinds <= KNOWN_KINDS:
        raise HTTPException(400, "unknown activity kind")
    response.headers["Cache-Control"] = "no-store"
    return store.list_events(
        source=source, kinds=kinds, q=q, before=event_id, after=after_id, limit=limit
    )


Text = Annotated[str, StringConstraints(min_length=1, max_length=200)]
Scalar = (
    Annotated[str, StringConstraints(max_length=2000)]
    | int
    | Annotated[float, Field(allow_inf_nan=False)]
    | bool
    | None
)


class IngestEvent(BaseModel):
    """One host-produced event. Pollers write their own sources directly."""

    model_config = ConfigDict(extra="forbid", strict=True)

    source: Literal[*INGEST_KINDS]
    kind: Text
    title: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    url: (
        Annotated[str, StringConstraints(max_length=2048, pattern=r"^https?://\S+$")]
        | None
    ) = None
    occurred_at: Annotated[str, StringConstraints(min_length=1, max_length=40)]
    external_id: Text
    extra: dict[Annotated[str, StringConstraints(min_length=1, max_length=64)], Scalar]


@app.post(f"{manifest.route}/api/events")
def ingest(body: IngestEvent, response: Response):
    if body.kind not in INGEST_KINDS[body.source]:
        raise HTTPException(422, "unknown kind for this source")
    try:
        occurred = datetime.fromisoformat(body.occurred_at)
        occurred_at = utc_timestamp(occurred)
    except ValueError, OverflowError:
        raise HTTPException(
            422, "occurred_at must be an ISO 8601 time with a timezone"
        ) from None
    extra = json.dumps(body.extra, separators=(",", ":"), allow_nan=False)
    if len(extra.encode()) > MAX_EXTRA_BYTES:
        raise HTTPException(422, f"extra is over {MAX_EXTRA_BYTES} bytes")
    # The serialized form keeps each key next to its value, as in "api_key":"...".
    texts = [body.title, body.url or "", body.external_id, extra]
    texts += [*body.extra]
    texts += [value for value in body.extra.values() if isinstance(value, str)]
    if any(redact_secrets(text) != text for text in texts):
        raise HTTPException(422, "event holds a secret-looking value")
    event = Event(
        body.source,
        body.kind,
        body.title,
        body.url,
        None,
        None,
        occurred_at,
        body.external_id,
        body.extra,
    )
    event_id, created = store.ingest_event(event)
    response.headers["Cache-Control"] = "no-store"
    return {"id": event_id, "created": created}


def _stored_event(id: str) -> dict | None:
    event_id = int(id) if len(id) <= 19 and id.isascii() and id.isdecimal() else 0
    return store.get_event(event_id) if 0 < event_id < 2**63 else None


@app.get(f"{manifest.route}/api/events/{{id}}/detail")
def event_detail(id: str):
    event = _stored_event(id)
    if event is None:
        status, payload = (
            404,
            {"event": None, "detail": None, "error": "Activity event not found"},
        )
    else:
        status, payload = detail.resolve(event, REPO_ROOT)
    return JSONResponse(
        payload, status_code=status, headers={"Cache-Control": "no-store"}
    )


@app.get(f"{manifest.route}/api/events/{{id}}/image")
def event_image(id: str, url: str = Query(max_length=4096)):
    try:
        event = _stored_event(id)
        if event is None:
            raise image.ImageError(404, "Activity event not found")
        content_type, length, chunks = image.fetch(event, url, REPO_ROOT)
    except image.ImageError as exc:
        return JSONResponse(
            {"error": exc.message},
            status_code=exc.status,
            headers={"Cache-Control": "no-store"},
        )
    headers = {
        "Cache-Control": "private, max-age=3600",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'",
    }
    if length is not None:
        headers["Content-Length"] = str(length)
    return StreamingResponse(chunks, media_type=content_type, headers=headers)


@app.get(f"{manifest.route}/api/sources")
def sources(response: Response):
    response.headers["Cache-Control"] = "no-store"
    report = store.list_sources()
    if not linear.is_configured():
        for source in report["sources"]:
            if source["name"] == "linear":
                source.update(status="not_configured", error=None)
    return report


@app.get(f"{manifest.route}/healthz")
def healthz():
    return {"status": "ok"}
