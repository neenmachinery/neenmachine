import asyncio
import json
import re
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
from nm_core.web import install_guard
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from . import detail, image, runner, store, webhooks
from .model import INGEST_KINDS, KINDS, Event, utc_timestamp

KNOWN_KINDS = frozenset(
    kind for kinds in (*KINDS.values(), *INGEST_KINDS.values()) for kind in kinds
)
CURSOR = r"^[1-9][0-9]{0,18}$"
MAX_EXTRA_BYTES = 4096

manifest = load_manifest(Path(__file__).resolve().parents[2] / "service.toml")
ingress = webhooks.Ingress()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await to_thread(store.initialize)
    await to_thread(runner.initialize_feeds)
    stop_feeds = runner.start_feeds()
    refresh = asyncio.create_task(ingress.github.run())
    # A failed bind (None) is logged and leaves the API and the polls running.
    server = await ingress.serve()
    try:
        async with scheduled(manifest):
            yield
    finally:
        refresh.cancel()
        if server is not None:
            server.close()
            server.close_clients()
            await server.wait_closed()
        await to_thread(stop_feeds)


app = FastAPI(lifespan=lifespan, openapi_url=None)
install_guard(app, manifest.name)


MATCH_KEY = re.compile(r"[A-Za-z0-9_]{1,64}")
MAX_MATCHES = 8
# A waiter checks again this often without a signal: writes from another process.
WAIT_TICK_SECONDS = 5.0


def _kinds(kind: str | None) -> set[str]:
    kinds = {value.strip() for value in kind.split(",")} if kind else set()
    if not kinds <= KNOWN_KINDS:
        raise HTTPException(400, "unknown activity kind")
    return kinds


def _matches(match: list[str] | None) -> tuple[tuple[str, str], ...]:
    match = match or []
    if len(match) > MAX_MATCHES:
        raise HTTPException(422, f"at most {MAX_MATCHES} match filters")
    pairs = []
    for item in match:
        key, sep, value = item.partition("=")
        if not sep or not MATCH_KEY.fullmatch(key) or not 1 <= len(value) <= 200:
            raise HTTPException(
                422, "match is key=value: key of letters, digits, _; value 1-200 chars"
            )
        pairs.append((key, value))
    return tuple(pairs)


@app.get(f"{manifest.route}/api/events")
def events(
    response: Response,
    source: str | None = None,
    kind: str | None = None,
    q: str | None = None,
    scope: str | None = None,
    actor: str | None = None,
    match: Annotated[list[str] | None, Query()] = None,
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
    kinds = _kinds(kind)
    pairs = _matches(match)
    response.headers["Cache-Control"] = "no-store"
    return store.list_events(
        source=source,
        kinds=kinds,
        q=q,
        scope=scope,
        actor=actor,
        match=pairs,
        before=event_id,
        after=after_id,
        limit=limit,
    )


@app.get(f"{manifest.route}/api/events/wait")
async def wait_events(
    response: Response,
    after: str = Query(pattern=r"^0$|^latest$|" + CURSOR),
    source: str | None = None,
    kind: str | None = None,
    q: str | None = None,
    scope: str | None = None,
    actor: str | None = None,
    match: Annotated[list[str] | None, Query()] = None,
    timeout: float = Query(55, ge=0, le=300),
    limit: int = Query(50, ge=1, le=200),
):
    """Long-poll for events above `after` that pass every filter.

    Returns at once with matches, a scan budget cut, or `reset_required`; else
    waits up to `timeout` seconds and returns the head as the cursor.
    """
    after_id = None if after == "latest" else int(after)
    if after_id is not None and after_id > 2**63 - 1:
        raise HTTPException(422, "invalid activity cursor")
    filters = {
        "source": source,
        "kinds": _kinds(kind),
        "q": q,
        "scope": scope,
        "actor": actor,
        "match": _matches(match),
        "limit": limit,
    }
    response.headers["Cache-Control"] = "no-store"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    async with store.watch() as changed:
        while True:
            changed.clear()  # before the read: a commit during it wakes the wait
            result, done = await to_thread(store.wait_check, after=after_id, **filters)
            remaining = deadline - loop.time()
            if done or remaining <= 0:
                result["timed_out"] = not done
                return result
            after_id = int(result["cursor"])
            try:
                await asyncio.wait_for(
                    changed.wait(), min(WAIT_TICK_SECONDS, remaining)
                )
            except TimeoutError:
                pass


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
        status, payload = detail.resolve(event)
    return JSONResponse(
        payload, status_code=status, headers={"Cache-Control": "no-store"}
    )


@app.get(f"{manifest.route}/api/events/{{id}}/image")
def event_image(id: str, url: str = Query(max_length=4096)):
    try:
        event = _stored_event(id)
        if event is None:
            raise image.ImageError(404, "Activity event not found")
        content_type, length, chunks = image.fetch(event, url)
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
    return store.list_sources()


@app.get(f"{manifest.route}/api/webhooks")
def webhook_status(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return ingress.status()


@app.get(f"{manifest.route}/healthz")
def healthz():
    return {"status": "ok"}
