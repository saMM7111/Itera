"""Local HTTP entry point for reviewing a sprint."""

import asyncio
import json
import logging
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from secrets import compare_digest
from socket import socket
from types import FrameType
from typing import Annotated, Literal
from uuid import UUID

import uvicorn
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from .analysis import sprint_readiness
from .approvals import ApplyRequest, ApprovalAuthority, AuthorizationRejected, FixtureOutOfDate, verify_fixture
from .config import AppConfig, ConfigError
from .dashboard import add_dashboard
from .fixtures import demo_snapshot
from .jira import (
    JiraIssueChanged, JiraReadError, JiraWriteUncertain, approved_jira_change, capture_jira, check_jira_assignment,
    observe_jira_assignment,
)
from .planner import plan_greedy, plan_weighted, rank_assignees
from .rebalance import plan_rebalanced
from .review_store import ReviewConflict, ReviewNotFound, ReviewStore, StoreTimeout, StoreUnavailable
from .reviews import ReviewDecision, ReviewRequest, ReviewRevision, ReviewRun, build_review
from .scenarios import Scenario, compare_scenario
from .snapshot import Snapshot, SnapshotRecord
from .telemetry import Metrics, ObserveRequests, configure_logging


LOGGER = logging.getLogger("itera.api")
PLANNERS = {"greedy": plan_greedy, "weighted": plan_weighted, "rebalanced": plan_rebalanced}
DRAIN_TIMEOUT_SECONDS = 10
SavedVersion = Annotated[int | None, Query(ge=1)]


class PlanRequest(SnapshotRecord):
    strategy: Literal["greedy", "weighted", "rebalanced"] = "weighted"


@dataclass
class ReviewState:
    snapshot: Snapshot | None = None
    draining: bool = False


def _json_result(value: object) -> JSONResponse:
    return JSONResponse(jsonable_encoder(value, custom_encoder={Decimal: str}))


def _compute_review(
    snapshot: Snapshot, request: ReviewRequest, *, review_id: UUID | None = None, version: int = 1,
) -> ReviewRun:
    if request.scenario is None:
        result = PLANNERS[request.strategy or "weighted"](snapshot)
    else:
        result = compare_scenario(snapshot, request.scenario)
    proposal = jsonable_encoder(result, custom_encoder={Decimal: str})
    return build_review(snapshot, request, result, proposal, review_id=review_id, version=version)


def create_app(config: AppConfig | None = None, tracer_provider: TracerProvider | None = None) -> FastAPI:
    config = AppConfig.load() if config is None else config
    state = ReviewState()
    metrics = Metrics(config)
    store = ReviewStore(config.database, metrics) if config.database is not None else None
    authority = ApprovalAuthority(config.approval_secret) if config.approval_secret is not None else None
    jira = config.jira
    provider = tracer_provider or TracerProvider(
        sampler=ALWAYS_ON, resource=Resource({"service.name": config.service, "service.version": config.build_version}),
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        state.draining = False
        metrics.draining.set(0)
        try:
            if store is not None:
                await asyncio.to_thread(store.check_schema)
                if authority is not None:
                    await asyncio.to_thread(store.check_approval_schema)
                if jira is not None:
                    await asyncio.to_thread(store.check_jira_schema)
            if jira is None:
                state.snapshot = demo_snapshot()
            else:
                with metrics.jira_operation("capture"):
                    state.snapshot = await capture_jira(jira.scope, jira.email, jira.token.get_secret_value())
            LOGGER.info("Sprint available for review", extra={"event": "startup_completed"})
            yield
        finally:
            state.draining = True
            metrics.draining.set(1)
            state.snapshot = None
            provider.shutdown()
            LOGGER.info("Review service stopped", extra={"event": "shutdown_completed"})

    app = FastAPI(title="Itera", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.review = state
    app.state.metrics = metrics
    app.add_middleware(ObserveRequests, metrics=metrics, tracer=provider.get_tracer(__name__))
    bearer = HTTPBearer(auto_error=False)
    expected_token = config.review_token.get_secret_value().encode("ascii")

    def require_reviewer(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> Snapshot:
        if credentials is None or not compare_digest(credentials.credentials.encode(), expected_token):
            raise HTTPException(401, "Reviewer authentication required", headers={"WWW-Authenticate": "Bearer"})
        snapshot = state.snapshot
        if snapshot is None or state.draining:
            raise HTTPException(503, "Review service unavailable", headers={"Retry-After": "5"})
        return snapshot

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError) -> JSONResponse:
        return JSONResponse({"detail": "Invalid review request"}, status_code=422)

    async def database_error(request: Request, error: Exception) -> JSONResponse:
        return JSONResponse({"detail": "Review database unavailable"}, status_code=503,
                            headers={"Retry-After": "5"})

    app.add_exception_handler(StoreUnavailable, database_error)
    app.add_exception_handler(StoreTimeout, database_error)

    @app.exception_handler(ReviewNotFound)
    async def review_not_found(request: Request, error: ReviewNotFound) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=404)

    @app.exception_handler(ReviewConflict)
    async def review_conflict(request: Request, error: ReviewConflict) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.exception_handler(AuthorizationRejected)
    async def approval_rejected(request: Request, error: AuthorizationRejected) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=403)

    @app.exception_handler(FixtureOutOfDate)
    async def stale_fixture(request: Request, error: FixtureOutOfDate) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.exception_handler(JiraIssueChanged)
    async def stale_jira(request: Request, error: JiraIssueChanged) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.exception_handler(JiraWriteUncertain)
    async def unverified_jira(request: Request, error: JiraWriteUncertain) -> JSONResponse:
        return JSONResponse({"detail": str(error), "status": "uncertain"}, status_code=502)

    @app.exception_handler(JiraReadError)
    async def jira_unavailable(request: Request, error: JiraReadError) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=503)

    def require_store() -> ReviewStore:
        if store is None:
            raise HTTPException(503, "Review database is not configured")
        return store

    def require_authority() -> ApprovalAuthority:
        if authority is None:
            raise HTTPException(503, "Review approvals are not configured")
        return authority

    @app.get("/health/startup")
    def startup() -> JSONResponse:
        available = state.snapshot is not None
        return JSONResponse({"status": "ok" if available else "starting", "probe": "startup"}, 200 if available else 503)

    @app.get("/health/ready")
    def ready() -> JSONResponse:
        available = state.snapshot is not None and not state.draining
        checks = {}
        if available and store is not None:
            available = store.check_available()
            checks["database"] = "ok" if available else "unavailable"
        body: dict[str, str | dict[str, str]] = {"status": "ok" if available else "not_ready", "probe": "readiness"}
        if checks:
            body["checks"] = checks
        return JSONResponse(body, 200 if available else 503)

    @app.get("/health/live")
    def live() -> dict[str, str]:
        return {"status": "ok", "probe": "liveness"}

    @app.get("/metrics")
    def scrape() -> Response:
        return Response(generate_latest(metrics.registry), headers={"Content-Type": CONTENT_TYPE_LATEST})

    router = APIRouter(prefix="/api")

    @router.get("/snapshot")
    def snapshot_for_review(snapshot: Annotated[Snapshot, Depends(require_reviewer)]) -> Snapshot:
        return snapshot

    @router.post("/plans")
    def create_plan(request: PlanRequest, snapshot: Annotated[Snapshot, Depends(require_reviewer)]) -> JSONResponse:
        with metrics.operation("plan"):
            return _json_result(PLANNERS[request.strategy](snapshot))

    @router.post("/scenarios")
    def create_scenario(request: Scenario, snapshot: Annotated[Snapshot, Depends(require_reviewer)]) -> JSONResponse:
        try:
            with metrics.operation("scenario"):
                return _json_result(compare_scenario(snapshot, request))
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    @router.get("/assignees/{issue_key}")
    def assignees(issue_key: str, snapshot: Annotated[Snapshot, Depends(require_reviewer)]) -> JSONResponse:
        try:
            with metrics.operation("rank_assignees"):
                return _json_result(rank_assignees(snapshot, issue_key))
        except ValueError as error:
            raise HTTPException(404, str(error)) from None

    @router.get("/readiness")
    def readiness(snapshot: Annotated[Snapshot, Depends(require_reviewer)]) -> JSONResponse:
        with metrics.operation("readiness"):
            return _json_result(sprint_readiness(snapshot))

    @router.post("/reviews", status_code=201)
    def save_review(request: ReviewRequest, snapshot: Annotated[Snapshot, Depends(require_reviewer)]) -> JSONResponse:
        database = require_store()
        try:
            with metrics.operation("create_review"):
                record = _compute_review(snapshot, request)
                database.insert(record)
        except ValueError:
            raise HTTPException(422, "Invalid review scope") from None
        return JSONResponse(record.model_dump(mode="json"), status_code=201)

    def find_review(review_id: UUID, version: int | None = None) -> ReviewRun:
        record = require_store().get(review_id, version)
        if record is None:
            raise ReviewNotFound("Review not found")
        return record

    @router.get("/reviews/{review_id}", dependencies=[Depends(require_reviewer)])
    def stored_review(review_id: UUID, version: SavedVersion = None) -> JSONResponse:
        return _json_result(find_review(review_id, version))

    @router.get("/reviews/{review_id}/diff", dependencies=[Depends(require_reviewer)])
    def stored_diff(review_id: UUID, version: SavedVersion = None) -> JSONResponse:
        record = find_review(review_id, version)
        return _json_result({"review_id": record.review_id, "version": record.version, "diff": record.diff})

    @router.post("/reviews/{review_id}/reject", dependencies=[Depends(require_reviewer)])
    def reject_review(review_id: UUID, request: ReviewDecision) -> JSONResponse:
        with metrics.operation("reject_review"):
            record = require_store().reject(review_id, request.version)
        return _json_result(record)

    @router.post("/reviews/{review_id}/revise", status_code=201, dependencies=[Depends(require_reviewer)])
    def revise_review(review_id: UUID, request: ReviewRevision) -> JSONResponse:
        with metrics.operation("revise_review"):
            current = find_review(review_id)
            if current.version != request.version:
                raise ReviewConflict("Review version changed. Open the latest version.")
            if current.status not in {"pending", "approved"}:
                raise ReviewConflict("This review is closed")
            try:
                record = _compute_review(current.snapshot, request.request, review_id=review_id, version=current.version + 1)
            except ValueError:
                raise HTTPException(422, "Invalid review scope") from None
            require_store().revise(record)
        return JSONResponse(record.model_dump(mode="json"), status_code=201)

    @router.post("/reviews/{review_id}/approve", dependencies=[Depends(require_reviewer)])
    def approve_review(review_id: UUID, request: ReviewDecision) -> JSONResponse:
        with metrics.operation("approve_review"):
            signer = require_authority()
            verifier = (lambda run: approved_jira_change(jira.scope, jira.apply_issue, run)) if jira is not None else None
            grant = require_store().approve(review_id, request.version, verifier)
            authorization = signer.issue(grant)
        payload = {"review_id": review_id, "version": request.version, "authorization": authorization,
                   "expires_at": grant.expires_at}
        return JSONResponse(jsonable_encoder(payload), headers={"Cache-Control": "no-store"})

    @router.post("/reviews/{review_id}/apply")
    async def apply_review(
        review_id: UUID, request: ApplyRequest, snapshot: Annotated[Snapshot, Depends(require_reviewer)],
    ) -> JSONResponse:
        grant = require_authority().read(request.authorization)
        if (grant.review_id, grant.version) != (review_id, request.version):
            raise AuthorizationRejected("Approval does not match this review version")
        database = require_store()
        record = await asyncio.to_thread(database.authorized_review, grant)
        if record.snapshot.source == "jira":
            if jira is None:
                raise AuthorizationRejected("Jira execution is disabled")
            change = approved_jira_change(jira.scope, jira.apply_issue, record)
            with metrics.operation("jira_check" if request.dry_run else "jira_apply"):
                if not request.dry_run:
                    await asyncio.to_thread(database.claim_jira, grant, jira.scope.site, change.issue_key)
                try:
                    with metrics.jira_operation("check_assignment" if request.dry_run else "apply_assignment"):
                        await check_jira_assignment(
                            jira.scope, record, change, grant, jira.email, jira.token.get_secret_value(),
                            dry_run=request.dry_run,
                        )
                except JiraWriteUncertain:
                    await asyncio.to_thread(database.finish_jira, grant, "jira_apply_uncertain")
                    raise
                except (JiraReadError, AuthorizationRejected):
                    if not request.dry_run:
                        await asyncio.to_thread(database.finish_jira, grant, "jira_apply_refused")
                    raise
                if not request.dry_run:
                    await asyncio.to_thread(database.finish_jira, grant, "jira_applied")
                    return _json_result({"review_id": review_id, "version": request.version, "status": "applied",
                                         "source": "jira", "issue_key": change.issue_key})
        if request.dry_run:
            if record.snapshot.source == "fixture":
                verify_fixture(record, snapshot)
            return _json_result({"review_id": review_id, "version": request.version, "dry_run": True, "diff": record.diff})
        with metrics.operation("fixture_apply"):
            if not config.fixture_apply_enabled:
                raise AuthorizationRejected("Fixture execution is disabled")
            result = await asyncio.to_thread(database.execute_fixture, grant, snapshot)
        return _json_result({"review_id": review_id, "version": request.version, "status": "simulated",
                             "source": "fixture", "snapshot": result})

    @router.get("/reviews/{review_id}/execution", dependencies=[Depends(require_reviewer)])
    def stored_execution(review_id: UUID, version: SavedVersion = None) -> JSONResponse:
        run = find_review(review_id, version)
        execution = require_store().fixture_execution(run) if run.status == "simulated" else None
        if execution is None:
            raise HTTPException(404, "No fixture execution recorded for this review version")
        completed_at, snapshot = execution
        return _json_result({"review_id": review_id, "version": run.version, "status": "simulated",
                             "source": "fixture", "completed_at": completed_at, "snapshot": snapshot})

    @router.post("/reviews/{review_id}/reconcile", dependencies=[Depends(require_reviewer)])
    async def reconcile_jira(review_id: UUID, request: ReviewDecision) -> JSONResponse:
        if jira is None:
            raise AuthorizationRejected("Jira access is not configured")
        database = require_store()
        with metrics.operation("jira_reconcile"):
            run = await asyncio.to_thread(database.jira_reconciliation_review, review_id, request.version)
            if run.status != "applied":
                with metrics.jira_operation("observe_assignment"):
                    verified = await observe_jira_assignment(jira.scope, run, jira.email, jira.token.get_secret_value())
                run = await asyncio.to_thread(database.record_jira_observation, review_id, run.version, verified)
        return _json_result({"review_id": review_id, "version": run.version, "status": run.status})

    @router.get("/reviews/{review_id}/audit", dependencies=[Depends(require_reviewer)])
    def stored_audit(review_id: UUID) -> JSONResponse:
        events = require_store().audit(review_id)
        if not events:
            raise HTTPException(404, "Review not found")
        return _json_result({"review_id": review_id, "events": events})

    app.include_router(router)
    add_dashboard(
        app, require_reviewer, find_review, metrics, can_save=store is not None,
        approvals_enabled=authority is not None, fixture_apply_enabled=config.fixture_apply_enabled,
        read_audit=store.audit if store is not None else None, jira_available=jira is not None,
    )
    return app


class ReviewServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, state: ReviewState, metrics: Metrics) -> None:
        super().__init__(config)
        self.review_state = state
        self.metrics = metrics

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        self.review_state.draining = True
        super().handle_exit(sig, frame)

    async def shutdown(self, sockets: list[socket] | None = None) -> None:
        self.review_state.draining = True
        self.metrics.draining.set(1)
        LOGGER.info("Review service is draining", extra={
            "event": "shutdown_started", "drainTimeoutSeconds": DRAIN_TIMEOUT_SECONDS,
            "activeTasks": len(self.server_state.tasks),
        })
        await super().shutdown(sockets)


def main() -> None:
    try:
        config = AppConfig.load()
    except ConfigError as error:
        sys.stderr.write(json.dumps({
            "timestamp": datetime.now(UTC).isoformat(), "level": "ERROR", "loggerName": LOGGER.name,
            "event": "configuration_rejected", "message": str(error),
        }) + "\n")
        raise SystemExit(2) from None

    configure_logging(config)
    app = create_app(config)
    server_config = uvicorn.Config(
        app, host=config.host, port=config.port, access_log=False, log_config=None,
        timeout_graceful_shutdown=DRAIN_TIMEOUT_SECONDS, proxy_headers=False,
    )
    ReviewServer(server_config, app.state.review, app.state.metrics).run()


if __name__ == "__main__":
    main()
