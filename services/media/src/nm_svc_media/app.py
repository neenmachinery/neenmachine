"""Safe blocked-by-default FastAPI entrypoint for the media service."""

from __future__ import annotations

import logging
import re
import threading
from asyncio import to_thread
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, cast

from fastapi import APIRouter, FastAPI, Query, Request, Response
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
    DEFAULT_CANDIDATE_LIST_LIMIT,
    EXTERNAL_COPY_NOTICE,
    MAX_DETAIL_FILES,
    CandidateDetailRecord,
    CandidateDetailResponse,
    CandidateFileKind,
    CandidateFileSummaryResponse,
    CandidateImportSummaryResponse,
    CandidateListResponse,
    CandidateLocation,
    CandidatePlanSummaryResponse,
    CandidateSummaryResponse,
    CapacityStatusResponse,
    CapturePhase,
    DeliveryOutboxSummaryResponse,
    DeliveryStatusResponse,
    HealthResponse,
    JellyfinStatusResponse,
    ManualImportRequest,
    ManualImportResponse,
    MediaError,
    OutboxKind,
    OutboxState,
    PlanPhase,
    ReadinessState,
    ReviewReason,
    RootStatusResponse,
    SchemaError,
    StatusResponse,
    candidate_can_manual_import,
    candidate_display_name,
    cast_candidate_state,
    parse_candidate_state_filter,
    safe_display_name,
    summarize_delivery_state,
    validate_list_bounds,
)
from .mount import MountCheckResult, MountGuard
from .reconciler import _RECONCILE_LOCK
from .removals import Removals, read_holds
from .upload_api import _bad, _read_bounded, _single, build_upload_router
from .uploads import UPLOAD_BODY, UPLOAD_OWNER, UploadAuthority, UploadError

logger = logging.getLogger("nm_core.media")
_STRONG_VERSION = re.compile(r'"([1-9][0-9]{0,17})"')
_HEX32 = re.compile(r"[0-9a-f]{32}")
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
MountGuardFactory = Callable[[MediaConfig], MountGuard]

_GATE_WAIT_SECONDS = 2.0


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


def _proposed_target(detail: CandidateDetailRecord) -> str | None:
    if detail.import_record is not None:
        return detail.import_record.target_relpath
    if detail.plan is not None:
        return detail.plan.target_relpath
    return None


def _to_candidate_summary(detail: CandidateDetailRecord) -> CandidateSummaryResponse:
    cand = detail.candidate
    subtitle_count = sum(1 for item in cand.files if item.kind == "subtitle")
    total_bytes = sum(item.size for item in cand.files)
    return CandidateSummaryResponse(
        id=cand.id,
        display_name=candidate_display_name(cand),
        state=cast_candidate_state(cand.state),
        location=cast(CandidateLocation, cand.location),
        version=cand.version,
        parsed_title=cand.parsed_title,
        parsed_year=cand.parsed_year,
        proposed_title=cand.proposed_title,
        proposed_year=cand.proposed_year,
        review_reason=cast(ReviewReason | None, cand.review_reason),
        proposed_target=_proposed_target(detail),
        can_manual_import=candidate_can_manual_import(cand, detail.plan),
        file_count=len(cand.files),
        subtitle_count=subtitle_count,
        total_bytes=total_bytes,
        delivery_state=summarize_delivery_state(detail.deliveries),
        first_seen_at=cand.first_seen_at,
        updated_at=cand.updated_at,
    )


def _to_candidate_detail(detail: CandidateDetailRecord) -> CandidateDetailResponse:
    cand = detail.candidate
    shown_files = cand.files[:MAX_DETAIL_FILES]
    files_payload = [
        CandidateFileSummaryResponse(
            kind=cast(CandidateFileKind, item.kind),
            name=safe_display_name(item.current_relpath),
            size=item.size,
            capture_phase=cast(CapturePhase, item.capture_phase),
        )
        for item in shown_files
    ]
    plan_payload = (
        CandidatePlanSummaryResponse(
            normalized_title=detail.plan.normalized_title,
            year=detail.plan.year,
            target_relpath=detail.plan.target_relpath,
            phase=cast(PlanPhase, detail.plan.phase),
            created_at=detail.plan.created_at,
        )
        if detail.plan is not None
        else None
    )
    import_payload = (
        CandidateImportSummaryResponse(
            id=detail.import_record.id,
            title=detail.import_record.title,
            year=detail.import_record.year,
            target_relpath=detail.import_record.target_relpath,
            imported_at=detail.import_record.imported_at,
        )
        if detail.import_record is not None
        else None
    )
    deliveries_payload = [
        DeliveryOutboxSummaryResponse(
            kind=cast(OutboxKind, item.kind),
            state=cast(OutboxState, item.state),
            attempts=item.attempts,
            next_attempt_at=item.next_attempt_at,
            last_error_code=item.last_error_code,
            delivered_at=item.delivered_at,
        )
        for item in detail.deliveries
    ]
    return CandidateDetailResponse(
        id=cand.id,
        display_name=candidate_display_name(cand),
        state=cast_candidate_state(cand.state),
        location=cast(CandidateLocation, cand.location),
        version=cand.version,
        parsed_title=cand.parsed_title,
        parsed_year=cand.parsed_year,
        proposed_title=cand.proposed_title,
        proposed_year=cand.proposed_year,
        review_reason=cast(ReviewReason | None, cand.review_reason),
        proposed_target=_proposed_target(detail),
        can_manual_import=candidate_can_manual_import(cand, detail.plan),
        file_count=len(cand.files),
        files_truncated=len(cand.files) > MAX_DETAIL_FILES,
        total_bytes=sum(item.size for item in cand.files),
        files=files_payload,
        plan=plan_payload,
        import_record=import_payload,
        deliveries=deliveries_payload,
        delivery_state=summarize_delivery_state(detail.deliveries),
        first_seen_at=cand.first_seen_at,
        stable_since=cand.stable_since,
        updated_at=cand.updated_at,
    )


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


def _build_api_router(
    *,
    config_loader: ConfigLoader,
    mount_checker: MountChecker,
    jellyfin_prober: JellyfinProber,
    database: Path | None,
    reconcile_lock: threading.Lock,
    removals: Removals,
) -> APIRouter:
    api = APIRouter(prefix=f"{manifest.route}/api")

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

    @api.get("/candidates", response_model=CandidateListResponse)
    async def list_candidates(
        state: Annotated[list[str] | None, Query()] = None,
        limit: int = DEFAULT_CANDIDATE_LIST_LIMIT,
        offset: int = 0,
    ) -> CandidateListResponse:
        states = parse_candidate_state_filter(state)
        clean_limit, clean_offset = validate_list_bounds(limit, offset)
        page = await to_thread(
            storage.list_candidates_page,
            states=states,
            limit=clean_limit,
            offset=clean_offset,
            database=database,
        )
        return CandidateListResponse(
            items=[_to_candidate_summary(item) for item in page.items],
            total=page.total,
            limit=page.limit,
            offset=page.offset,
            has_more=(page.offset + len(page.items)) < page.total,
            states=[cast_candidate_state(s) for s in page.states],
        )

    @api.get("/candidates/{candidate_id}", response_model=CandidateDetailResponse)
    async def get_candidate(candidate_id: str) -> CandidateDetailResponse:
        detail = await to_thread(
            storage.get_candidate_detail,
            candidate_id,
            database=database,
        )
        return _to_candidate_detail(detail)

    @api.post(
        "/candidates/{candidate_id}/import",
        response_model=ManualImportResponse,
        status_code=202,
    )
    async def queue_candidate_import(
        candidate_id: str,
        payload: ManualImportRequest,
    ) -> ManualImportResponse:
        def _queue_under_gate():
            # Manual queue shares the reconcile mutation gate; contention fails promptly.
            if not reconcile_lock.acquire(timeout=_GATE_WAIT_SECONDS):
                raise UploadError(
                    409,
                    "item_busy",
                    "This item is being processed. Try again.",
                    retry_after=5,
                )
            try:
                # The removal hold view is read inside the gate; held scope is left alone.
                holds = read_holds(database=database)
                if holds is None:
                    raise UploadError(
                        503, "media_unavailable", "Media storage is not available."
                    )
                detail = storage.get_candidate_detail(candidate_id, database=database)
                if holds.covers(detail.candidate.files):
                    raise UploadError(
                        409,
                        "item_busy",
                        "This item is being processed. Try again.",
                        retry_after=5,
                    )
                return storage.queue_review_import(
                    candidate_id,
                    expected_version=payload.expected_version,
                    title=payload.title,
                    year=payload.year,
                    database=database,
                )
            finally:
                reconcile_lock.release()

        cand, plan = await to_thread(_queue_under_gate)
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

    @api.delete("/candidates/{candidate_id}", status_code=204)
    async def remove_candidate(candidate_id: str, request: Request) -> Response:
        """Confirmed permanent removal: 204 only once the bytes and the record are gone."""
        if not _HEX32.fullmatch(candidate_id):
            raise _bad("invalid_id")
        if_match = _single(request, "if-match")
        if if_match is None:
            raise UploadError(428, "version_required", "A version is required.")
        version = _STRONG_VERSION.fullmatch(if_match.strip())
        if version is None:
            raise _bad("invalid_version")
        if await _read_bounded(request, 0):
            raise _bad()
        await to_thread(removals.remove, candidate_id, int(version.group(1)))
        return Response(status_code=204)

    return api


def create_app(
    *,
    config_loader: ConfigLoader = load_config,
    mount_checker: MountChecker = _default_mount_check,
    jellyfin_prober: JellyfinProber = probe_jellyfin,
    database: Path | None = None,
    enable_scheduler: bool = True,
    mount_guard_factory: MountGuardFactory = MountGuard,
    reconcile_lock: threading.Lock = _RECONCILE_LOCK,
    upload_owner: threading.Lock = UPLOAD_OWNER,
    upload_body: threading.Lock = UPLOAD_BODY,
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
        try:
            await to_thread(authority.sweep)
        except Exception as exc:  # noqa: BLE001 - absent media never blocks startup
            logger.warning(
                "media: upload_sweep_failed error_type=%s", type(exc).__name__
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

    @application.exception_handler(UploadError)
    async def on_upload_error(_request: Request, exc: UploadError) -> JSONResponse:
        logger.warning(
            "media: request_rejected code=%s status=%d", exc.code, exc.status
        )
        body: dict[str, object] = {"code": exc.code, "detail": exc.detail}
        if exc.offset is not None:
            body["offset"] = exc.offset
        headers = dict(_NO_STORE_HEADERS)
        if exc.retry_after is not None:
            headers["Retry-After"] = str(exc.retry_after)
        return JSONResponse(body, status_code=exc.status, headers=headers)

    authority = UploadAuthority(
        config_loader=config_loader,
        mount_guard_factory=mount_guard_factory,
        database=database,
        owner=upload_owner,
        body=upload_body,
    )
    application.include_router(
        _build_api_router(
            config_loader=config_loader,
            mount_checker=mount_checker,
            jellyfin_prober=jellyfin_prober,
            database=database,
            reconcile_lock=reconcile_lock,
            removals=Removals(
                config_loader=config_loader,
                mount_guard_factory=mount_guard_factory,
                database=database,
                reconcile=reconcile_lock,
            ),
        )
    )
    application.include_router(
        build_upload_router(
            prefix=f"{manifest.route}/api",
            config_loader=config_loader,
            uploads=authority,
            database=database,
        )
    )
    return application


app = create_app()
