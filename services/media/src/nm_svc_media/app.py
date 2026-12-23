"""Safe blocked-by-default FastAPI entrypoint for the media service."""

from __future__ import annotations

import logging
from asyncio import to_thread
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from nm_core.manifest import load_manifest
from nm_core.scheduler import scheduled
from nm_core.web import install_guard
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import storage
from .config import (
    CapacityAssessment,
    MediaConfig,
    evaluate_capacity,
    load_config,
)
from .jellyfin import JellyfinProbeResult, probe_jellyfin
from .model import (
    EXTERNAL_COPY_NOTICE,
    CapacityStatusResponse,
    DeliveryStatusResponse,
    HealthResponse,
    JellyfinStatusResponse,
    ManualImportRequest,
    ManualImportResponse,
    MediaError,
    ReadinessState,
    RootStatusResponse,
    SchemaError,
    StatusResponse,
)
from .mount import MountCheckResult, MountGuard

logger = logging.getLogger("nm_core.media")
manifest = load_manifest(Path(__file__).resolve().parents[2] / "service.toml")

_NO_STORE_HEADERS = {"Cache-Control": "no-store"}

_HTTP_STATUS_RESPONSES: dict[int, tuple[str, str]] = {
    400: ("bad_request", "Bad request."),
    403: ("forbidden", "Forbidden."),
    404: ("not_found", "Not found."),
    405: ("method_not_allowed", "Method not allowed."),
}

ConfigLoader = Callable[[], MediaConfig]
MountChecker = Callable[[MediaConfig], MountCheckResult]
JellyfinProber = Callable[[MediaConfig], JellyfinProbeResult]


@dataclass(frozen=True, slots=True)
class _EvaluatedState:
    config: MediaConfig
    mount: MountCheckResult
    capacity: CapacityAssessment
    jellyfin: JellyfinProbeResult
    readiness: ReadinessState
    reasons: list[str]


class _PrivateResponseMiddleware:
    """Apply Cache-Control: no-store and prevent exception leaks in responses or logs."""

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
        except Exception as exc:  # noqa: BLE001 - never leak private config/path details
            logger.error("media: internal_error error_type=%s", type(exc).__name__)

        if started:
            raise RuntimeError("media response interrupted")
        await _fixed_error(
            500, "internal_error", "Media service could not complete the request."
        )(scope, receive, send_no_store)


def _fixed_error(status_code: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse(
        {"code": code, "detail": detail},
        status_code=status_code,
        headers=_NO_STORE_HEADERS,
    )


def _default_mount_check(cfg: MediaConfig) -> MountCheckResult:
    return MountGuard(cfg).check()


def _evaluate_runtime(
    config_loader: ConfigLoader,
    mount_checker: MountChecker,
    jellyfin_prober: JellyfinProber,
    *,
    pending_deliveries: int = 0,
) -> _EvaluatedState:
    cfg = config_loader()
    mount = mount_checker(cfg)
    capacity = evaluate_capacity(
        mount.free_bytes if mount.ok else None,
        cfg.reserve_bytes,
        cfg.warning_bytes,
    )
    jellyfin = jellyfin_prober(cfg)

    reasons: list[str] = []

    def _add(code: str | None) -> None:
        if code and code not in reasons:
            reasons.append(code)

    for issue in cfg.capacity_issues:
        _add(issue)

    if not mount.ok:
        _add("root")
        _add(mount.reason)

    if capacity.state in ("blocked", "warning", "unknown"):
        _add("capacity")
        _add(capacity.reason)

    if jellyfin.state != "reachable":
        _add(jellyfin.reason or f"jellyfin_{jellyfin.state}")

    if cfg.jellyfin_web_url_state == "missing":
        _add("jellyfin_web_url_missing")
    elif cfg.jellyfin_web_url_state == "invalid":
        _add("jellyfin_web_url_invalid")

    if pending_deliveries > 0:
        _add("delivery_pending")

    if (
        not mount.ok
        or not cfg.capacity_config_valid
        or capacity.state in ("blocked", "unknown")
    ):
        readiness: ReadinessState = "blocked"
    elif capacity.state == "warning":
        readiness = "warning"
    elif (
        jellyfin.state != "reachable"
        or cfg.jellyfin_web_url_state != "configured"
        or pending_deliveries > 0
    ):
        readiness = "degraded"
    else:
        readiness = "ready"

    return _EvaluatedState(
        config=cfg,
        mount=mount,
        capacity=capacity,
        jellyfin=jellyfin,
        readiness=readiness,
        reasons=reasons,
    )


def create_app(
    *,
    config_loader: ConfigLoader = load_config,
    mount_checker: MountChecker = _default_mount_check,
    jellyfin_prober: JellyfinProber = probe_jellyfin,
    database: Path | None = None,
    enable_scheduler: bool = True,
) -> FastAPI:
    """Create the guarded media FastAPI app with injectable runtime probes."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            await to_thread(storage.initialize, database)
        except SchemaError:
            raise
        except Exception:  # noqa: BLE001 - avoid logging raw storage/path exceptions
            raise SchemaError("media schema initialization failed.") from None
        summary = await to_thread(storage.status_summary, database=database)
        state = await to_thread(
            _evaluate_runtime,
            config_loader,
            mount_checker,
            jellyfin_prober,
            pending_deliveries=summary.pending_deliveries,
        )
        logger.info(
            "media startup: schema=v1 readiness=%s capacity=%s reasons=%s",
            state.readiness,
            state.capacity.state,
            ",".join(state.reasons) if state.reasons else "none",
        )
        if enable_scheduler:
            async with scheduled(manifest):
                yield
        else:
            yield

    application = FastAPI(
        lifespan=lifespan,
        openapi_url=None,
        redirect_slashes=False,
    )
    install_guard(application, manifest.name)
    application.add_middleware(_PrivateResponseMiddleware)

    @application.exception_handler(MediaError)
    async def on_media_error(_request: Request, exc: MediaError) -> JSONResponse:
        logger.warning(
            "media: request_rejected code=%s status=%d", exc.code, exc.status
        )
        return _fixed_error(exc.status, exc.code, exc.detail)

    @application.exception_handler(RequestValidationError)
    async def on_validation_error(
        _request: Request, _exc: RequestValidationError
    ) -> JSONResponse:
        logger.warning("media: request_rejected code=invalid_request status=422")
        return _fixed_error(422, "invalid_request", "Invalid request.")

    @application.exception_handler(StarletteHTTPException)
    async def on_http_error(
        _request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        code, detail = _HTTP_STATUS_RESPONSES.get(
            exc.status_code, ("request_error", "Request rejected.")
        )
        return _fixed_error(exc.status_code, code, detail)

    api = APIRouter(prefix=f"{manifest.route}/api")

    @application.get(f"{manifest.route}/healthz", response_model=HealthResponse)
    async def healthz() -> HealthResponse:
        summary = await to_thread(storage.status_summary, database=database)
        state = await to_thread(
            _evaluate_runtime,
            config_loader,
            mount_checker,
            jellyfin_prober,
            pending_deliveries=summary.pending_deliveries,
        )
        return HealthResponse(
            status="ok",
            readiness=state.readiness,
            capacity=state.capacity.state,
            reasons=state.reasons,
        )

    @api.get("/status", response_model=StatusResponse)
    async def status() -> StatusResponse:
        summary = await to_thread(storage.status_summary, database=database)
        state = await to_thread(
            _evaluate_runtime,
            config_loader,
            mount_checker,
            jellyfin_prober,
            pending_deliveries=summary.pending_deliveries,
        )
        return StatusResponse(
            status="ok",
            readiness=state.readiness,
            reasons=state.reasons,
            root=RootStatusResponse(
                readiness="ready" if state.mount.ok else "blocked",
                reason=state.mount.reason,
                layout_verified=state.mount.layout_verified,
            ),
            capacity=CapacityStatusResponse(
                state=state.capacity.state,
                free_bytes=state.capacity.free_bytes,
                reserve_bytes=state.capacity.reserve_bytes,
                warning_bytes=state.capacity.warning_bytes,
                headroom_bytes=state.capacity.headroom_bytes,
                external_copy_notice=EXTERNAL_COPY_NOTICE,
            ),
            jellyfin=JellyfinStatusResponse(
                state=state.jellyfin.state,
                reason=state.jellyfin.reason,
                api_key_configured=state.config.jellyfin_api_key_state == "configured",
                web_url=state.config.jellyfin_web_url,
                web_url_state=state.config.jellyfin_web_url_state,
            ),
            candidate_counts=summary.candidate_counts,
            delivery=DeliveryStatusResponse(
                pending_count=summary.pending_deliveries,
                oldest_pending_at=summary.oldest_pending_delivery_at,
            ),
        )

    @api.post(
        "/candidates/{candidate_id}/import",
        response_model=ManualImportResponse,
        status_code=202,
    )
    async def queue_candidate_import(
        candidate_id: str,
        payload: ManualImportRequest,
    ) -> ManualImportResponse:
        cand, plan = await to_thread(
            storage.queue_review_import,
            candidate_id,
            expected_version=payload.expected_version,
            title=payload.title,
            year=payload.year,
            database=database,
        )
        logger.info("media: manual_import_queued version=%d", cand.version)
        return ManualImportResponse(
            status="queued",
            id=cand.id,
            state="queued",
            location="review",
            version=cand.version,
            parsed_title=cand.parsed_title,
            parsed_year=cand.parsed_year,
            proposed_title=plan.normalized_title,
            proposed_year=plan.year,
            review_reason=cand.review_reason,
            target_relpath=plan.target_relpath,
            plan_phase="planned",
            updated_at=cand.updated_at,
        )

    application.include_router(api)
    return application


app = create_app()
