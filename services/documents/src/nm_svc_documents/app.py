"""FastAPI entrypoint for the encrypted documents vault service."""

from __future__ import annotations

import asyncio
import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from nm_core.db import DatabaseBusy
from nm_core.keychain import KeyAdapter
from nm_core.manifest import load_manifest
from nm_core.scheduler import scheduled
from nm_core.web import install_guard
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect
from starlette.routing import Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .api import (
    API_REQUEST_ERROR_RESPONSES,
    DOCUMENT_STATE_RESPONSES,
    DOMAIN_VALIDATION_RESPONSES,
    ApiRequestError,
    register_document_routes,
)
from .errors import (
    DocumentNotFoundError,
    DocumentStateError,
    DomainValidationError,
    InvalidIntakeError,
    VaultCorruptionError,
    VaultError,
    VaultNotReadyError,
    VersionConflictError,
)
from .intake import parse_intake_request, read_bounded_body, validate_magic_bytes
from .keychain import default_key_adapter
from .ocr import CancellableOCRBackend
from .processor import ClassifierFn, DocumentProcessor
from .reminders import (
    DEFAULT_CATCH_UP_ATTEMPTS,
    DEFAULT_CATCH_UP_RETRY_SECONDS,
    ActivityIngestClient,
    default_activity_client,
    startup_catch_up,
    validate_catch_up_params,
)
from .runner import (
    DEFAULT_ERROR_BACKOFF_SECONDS,
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_STOP_TIMEOUT_SECONDS,
    ProcessingRunner,
)
from .store import DocumentStore

_LOG = logging.getLogger("nm_core.documents")
manifest = load_manifest(Path(__file__).resolve().parents[2] / "service.toml")

_NO_STORE_HEADERS = {"Cache-Control": "no-store"}

_NOT_READY_RESPONSES: dict[str, tuple[int, str]] = {
    "setup_required": (503, "Vault setup is required."),
    "key_unavailable": (503, "Vault key is unavailable."),
}

_INTAKE_ERROR_RESPONSES: dict[str, tuple[int, str]] = {
    "invalid_source_kind": (422, "Invalid document source."),
    "invalid_source_ref": (422, "Invalid external id."),
    "invalid_query": (422, "Invalid query parameters."),
    "unsupported_mime": (415, "Unsupported media type."),
    "mime_mismatch": (415, "File content does not match declared media type."),
    "unsupported_content_encoding": (415, "Unsupported content encoding."),
    "empty_document": (422, "Document body is empty."),
    "file_too_large": (413, "Document exceeds the 25 MiB limit."),
    "invalid_content_length": (400, "Invalid Content-Length header."),
    "incomplete_body": (400, "Incomplete request body."),
}

_HTTP_STATUS_RESPONSES: dict[int, tuple[str, str]] = {
    400: ("bad_request", "Bad request."),
    403: ("forbidden", "Forbidden."),
    404: ("not_found", "Not found."),
    405: ("method_not_allowed", "Method not allowed."),
}


class _PrivateResponseMiddleware:
    """Disable caching and keep unexpected request errors out of server tracebacks."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def send_no_store(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
            await send(message)

        try:
            await self.app(scope, receive, send_no_store)
            return
        except ClientDisconnect:
            return
        except Exception as exc:  # noqa: BLE001 - request exceptions can contain private data
            _LOG.error("documents: internal_error error_type=%s", type(exc).__name__)

        if started:
            # Abort a partial transfer without attaching the original exception.
            raise RuntimeError("documents response interrupted")
        await _fixed_error(
            500, "internal_error", "Documents service could not complete the request."
        )(scope, receive, send_no_store)


def _fixed_error(
    status_code: int,
    code: str,
    detail: str,
    *,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    merged = {**_NO_STORE_HEADERS, **(headers or {})}
    return JSONResponse(
        {"code": code, "detail": detail},
        status_code=status_code,
        headers=merged,
    )


def _register_domain_exception_handlers(application: FastAPI) -> None:
    @application.exception_handler(ApiRequestError)
    async def on_api_request_error(
        _request: Request, exc: ApiRequestError
    ) -> JSONResponse:
        status, detail = API_REQUEST_ERROR_RESPONSES.get(
            exc.code, (422, "Invalid request.")
        )
        _LOG.warning("documents: request_rejected code=%s status=%d", exc.code, status)
        return _fixed_error(status, exc.code, detail)

    @application.exception_handler(DomainValidationError)
    async def on_domain_validation(
        _request: Request, exc: DomainValidationError
    ) -> JSONResponse:
        status, detail = DOMAIN_VALIDATION_RESPONSES.get(
            exc.code, (422, "Invalid request.")
        )
        _LOG.warning("documents: request_rejected code=%s status=%d", exc.code, status)
        return _fixed_error(status, exc.code, detail)

    @application.exception_handler(DocumentNotFoundError)
    async def on_not_found(
        _request: Request, exc: DocumentNotFoundError
    ) -> JSONResponse:
        _LOG.warning("documents: request_rejected code=%s status=404", exc.code)
        return _fixed_error(404, exc.code, "Document not found.")

    @application.exception_handler(VersionConflictError)
    async def on_version_conflict(
        _request: Request, exc: VersionConflictError
    ) -> JSONResponse:
        _LOG.warning("documents: request_rejected code=%s status=409", exc.code)
        return _fixed_error(409, exc.code, "Document version conflict.")

    @application.exception_handler(DocumentStateError)
    async def on_document_state(
        _request: Request, exc: DocumentStateError
    ) -> JSONResponse:
        status, detail = DOCUMENT_STATE_RESPONSES.get(
            exc.code, (409, "Document state conflict.")
        )
        _LOG.warning("documents: request_rejected code=%s status=%d", exc.code, status)
        return _fixed_error(status, exc.code, detail)


def _register_exception_handlers(application: FastAPI) -> None:
    @application.exception_handler(VaultNotReadyError)
    async def on_not_ready(_request: Request, exc: VaultNotReadyError) -> JSONResponse:
        status, detail = _NOT_READY_RESPONSES.get(
            exc.code, (503, "Vault is unavailable.")
        )
        _LOG.warning("documents: request_rejected code=%s status=%d", exc.code, status)
        return _fixed_error(status, exc.code, detail)

    @application.exception_handler(InvalidIntakeError)
    async def on_invalid_intake(
        _request: Request, exc: InvalidIntakeError
    ) -> JSONResponse:
        status, detail = _INTAKE_ERROR_RESPONSES.get(
            exc.code, (422, "Invalid intake request.")
        )
        _LOG.warning("documents: intake_rejected code=%s status=%d", exc.code, status)
        return _fixed_error(status, exc.code, detail)

    _register_domain_exception_handlers(application)

    @application.exception_handler(VaultCorruptionError)
    async def on_corruption(
        _request: Request, exc: VaultCorruptionError
    ) -> JSONResponse:
        _LOG.error("documents: vault_corrupted status=503")
        return _fixed_error(503, exc.code, "Vault integrity check failed.")

    @application.exception_handler(VaultError)
    async def on_vault_error(_request: Request, exc: VaultError) -> JSONResponse:
        _LOG.error("documents: vault_error code=%s status=500", exc.code)
        return _fixed_error(500, exc.code, "Vault error.")

    @application.exception_handler(RequestValidationError)
    async def on_validation_error(
        _request: Request, _exc: RequestValidationError
    ) -> JSONResponse:
        _LOG.warning("documents: intake_rejected code=invalid_request status=422")
        return _fixed_error(422, "invalid_request", "Invalid request.")

    @application.exception_handler(StarletteHTTPException)
    async def on_http_error(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        code, detail = _HTTP_STATUS_RESPONSES.get(
            exc.status_code, ("request_error", "Request rejected.")
        )
        extra_headers: dict[str, str] = {}
        if exc.status_code == 405:
            # Starlette reports only the first partial match. The collection
            # and detail paths each have separately registered methods.
            methods = {
                method
                for route in application.routes
                if route.matches(request.scope)[0] == Match.PARTIAL
                for method in getattr(route, "methods", ())
            }
            if exc.headers:
                methods.update(Headers(exc.headers).get("allow", "").split(","))
            extra_headers["Allow"] = ", ".join(
                sorted(m.strip() for m in methods if m.strip())
            )
        return _fixed_error(exc.status_code, code, detail, headers=extra_headers)

    @application.exception_handler(DatabaseBusy)
    async def on_database_busy(_request: Request, _exc: DatabaseBusy) -> JSONResponse:
        return _fixed_error(
            503,
            "database_busy",
            "database is busy; retry shortly.",
            headers={"Retry-After": "1"},
        )


async def _stop_catch_up_task(
    task: asyncio.Task[object],
    *,
    stop: asyncio.Event,
    thread_stop: threading.Event,
    timeout_seconds: float,
) -> None:
    thread_stop.set()
    stop.set()
    try:
        await asyncio.wait_for(task, timeout=timeout_seconds)
    except TimeoutError:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    except Exception as exc:  # noqa: BLE001 - content-free shutdown isolation
        _LOG.warning(
            "documents: startup_catch_up_shutdown_error error_type=%s",
            type(exc).__name__,
        )


@asynccontextmanager
async def _startup_catch_up_lifecycle(
    app_instance: FastAPI,
    *,
    store: DocumentStore,
    enabled: bool,
    activity_client: ActivityIngestClient | None,
    attempts: int,
    retry_seconds: float,
    stop_timeout_seconds: float,
):
    if not enabled or activity_client is None:
        app_instance.state.reminder_catch_up_task = None
        yield
        return
    catch_up_stop = asyncio.Event()
    catch_up_thread_stop = threading.Event()
    catch_up_task = asyncio.create_task(
        startup_catch_up(
            store,
            catch_up_stop,
            thread_stop=catch_up_thread_stop,
            activity_client=activity_client,
            attempts=attempts,
            retry_seconds=retry_seconds,
        )
    )
    app_instance.state.reminder_catch_up_task = catch_up_task
    try:
        yield
    finally:
        await _stop_catch_up_task(
            catch_up_task,
            stop=catch_up_stop,
            thread_stop=catch_up_thread_stop,
            timeout_seconds=stop_timeout_seconds,
        )


def create_app(
    *,
    key_adapter: KeyAdapter | None = None,
    db_path: Path | None = None,
    ocr_backend: CancellableOCRBackend | None = None,
    classifier: ClassifierFn | None = None,
    activity_client: ActivityIngestClient | None = None,
    reminder_catch_up_attempts: int = DEFAULT_CATCH_UP_ATTEMPTS,
    reminder_catch_up_retry_seconds: float = DEFAULT_CATCH_UP_RETRY_SECONDS,
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    error_backoff_seconds: float = DEFAULT_ERROR_BACKOFF_SECONDS,
    stop_timeout_seconds: float = DEFAULT_STOP_TIMEOUT_SECONDS,
) -> FastAPI:
    validated_attempts, validated_retry_seconds = validate_catch_up_params(
        reminder_catch_up_attempts, reminder_catch_up_retry_seconds
    )
    adapter = key_adapter if key_adapter is not None else default_key_adapter()
    store = DocumentStore(key_adapter=adapter, db_path=db_path)
    processor = DocumentProcessor(
        store,
        ocr_backend=ocr_backend,
        classifier=classifier,
    )
    runner = ProcessingRunner(
        processor,
        poll_interval_seconds=poll_interval_seconds,
        error_backoff_seconds=error_backoff_seconds,
        stop_timeout_seconds=stop_timeout_seconds,
    )
    # Only bind default loopback activity client for the standard service DB
    # path (`db_path is None`); isolated test apps inject `activity_client`.
    reminder_client = (
        activity_client
        if activity_client is not None
        else (default_activity_client() if db_path is None else None)
    )

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):
        await asyncio.to_thread(store.initialize)
        async with scheduled(manifest):
            readiness = await asyncio.to_thread(store.readiness)
            if readiness == "ready":
                runner.start()
            else:
                _LOG.info("documents: runner_disabled readiness=%s", readiness)
            try:
                async with _startup_catch_up_lifecycle(
                    app_instance,
                    store=store,
                    enabled=readiness == "ready",
                    activity_client=reminder_client,
                    attempts=validated_attempts,
                    retry_seconds=validated_retry_seconds,
                    stop_timeout_seconds=stop_timeout_seconds,
                ):
                    yield
            finally:
                # A stop timeout is a lifespan failure, not a successful shutdown.
                # The runner logs it and its daemon thread cannot hold up process exit.
                await asyncio.to_thread(runner.stop)

    application = FastAPI(
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    application.state.store = store
    application.state.processor = processor
    application.state.runner = runner
    application.state.activity_client = reminder_client
    application.state.reminder_catch_up_task = None
    install_guard(application, manifest.name)
    application.add_middleware(_PrivateResponseMiddleware)
    _register_exception_handlers(application)

    @application.get(f"{manifest.route}/healthz")
    async def healthz() -> dict[str, str]:
        return await asyncio.to_thread(store.health)

    @application.post(f"{manifest.route}/api/documents", status_code=202)
    async def ingest_document(request: Request) -> JSONResponse:
        readiness = await asyncio.to_thread(store.readiness)
        if readiness != "ready":
            raise VaultNotReadyError(readiness)
        params = parse_intake_request(request)
        raw_body = await read_bounded_body(
            request, expected_length=params.content_length
        )
        validate_magic_bytes(raw_body, params.mime)
        receipt = await asyncio.to_thread(
            store.ingest,
            raw_body,
            mime=params.mime,
            source_kind=params.source,
            source_ref=params.external_id,
        )
        if receipt.created:
            runner.wake()
        return JSONResponse(
            {"id": receipt.id, "status": "processing"},
            status_code=202,
            headers=_NO_STORE_HEADERS,
        )

    register_document_routes(application, prefix=f"{manifest.route}/api")
    return application


app = create_app()
