"""Bounded Prometheus metrics, JSON logging, and server trace correlation."""

import asyncio
import json
import logging
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from traceback import extract_tb
from typing import Literal
from uuid import uuid4

from opentelemetry.trace import SpanKind, StatusCode, Tracer
from prometheus_client import CollectorRegistry, Counter, GCCollector, Gauge, Histogram, PlatformCollector, ProcessCollector
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import AppConfig


LOGGER = logging.getLogger("itera.http")
MONITOR_PATHS = frozenset({"/metrics", "/health/startup", "/health/ready", "/health/live", "/health"})
HTTP_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "DELETE", "CONNECT", "OPTIONS", "TRACE", "PATCH"})
HTTP_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 1, 2.5, 5, 7.5, 10)
Operation = Literal[
    "plan", "scenario", "readiness", "rank_assignees", "create_review", "revise_review", "reject_review",
    "approve_review", "fixture_apply", "jira_check", "jira_apply", "jira_reconcile",
]
DatabaseOperation = Literal[
    "verify_schema", "readiness", "create_review", "read_review", "read_audit", "revise_review", "reject_review",
    "approve_review", "read_authorization", "fixture_apply", "read_execution", "claim_jira_apply", "finish_jira_apply",
    "read_jira_reconciliation", "record_jira_reconciliation",
]


def _metric_failure(location: str) -> None:
    LOGGER.warning("Metrics update failed", exc_info=True, extra={
        "event": "metrics_update_failed", "failureType": "instrumentation_error",
        "failureReason": "Could not update a local metric", "location": location,
    })


@contextmanager
def _track_active(gauge: Gauge, location: str) -> Iterator[None]:
    tracked = False
    try:
        gauge.inc()
        tracked = True
    except Exception:
        _metric_failure(location)
    try:
        yield
    finally:
        if tracked:
            try:
                gauge.dec()
            except Exception:
                _metric_failure(location)


@contextmanager
def _track_outcome(counter: Counter, duration: Histogram, labels: tuple[str, ...], location: str) -> Iterator[None]:
    start = perf_counter()
    outcome = "success"
    try:
        yield
    except (Exception, asyncio.CancelledError) as error:
        if isinstance(error, TimeoutError):
            outcome = "timeout"
        elif isinstance(error, asyncio.CancelledError):
            outcome = "cancelled"
        elif isinstance(error, ValueError):
            outcome = "rejected"
        else:
            outcome = "error"
        raise
    finally:
        try:
            counter.labels(*labels, outcome).inc()
            duration.labels(*labels, outcome).observe(perf_counter() - start)
        except Exception:
            _metric_failure(location)


class Metrics:
    def __init__(self, config: AppConfig) -> None:
        self.registry = registry = CollectorRegistry()
        ProcessCollector(registry=registry)
        PlatformCollector(registry=registry)
        GCCollector(registry=registry)
        Gauge("application_build_info", "Itera build identity", ("version", "commit"), registry=registry).labels(
            config.build_version, config.build_commit,
        ).set(1)
        labels = ("method", "route", "status_code")
        self.requests = Counter("http_server_requests_total", "Completed HTTP requests", labels, registry=registry)
        self.request_duration = Histogram(
            "http_server_request_duration_seconds", "HTTP request duration", labels, buckets=HTTP_BUCKETS, registry=registry,
        )
        self.requests_active = Gauge("http_server_requests_in_flight", "Active HTTP requests", registry=registry)
        self.draining = Gauge("application_draining", "Review service is draining", registry=registry)
        self.operations = Counter("application_operations_total", "Application operations", ("operation", "outcome"),
                                  registry=registry)
        self.operation_duration = Histogram(
            "application_operation_duration_seconds", "Application operation duration", ("operation", "outcome"),
            registry=registry,
        )
        self.operations_active = Gauge("application_operations_in_flight", "Active application operations",
                                       ("operation",), registry=registry)
        dependency_labels = ("dependency", "operation", "outcome")
        self.dependency_requests = Counter("application_dependency_requests_total", "Dependency calls",
                                           dependency_labels, registry=registry)
        self.dependency_duration = Histogram("application_dependency_request_duration_seconds", "Dependency call duration",
                                             dependency_labels, registry=registry)

    @contextmanager
    def operation(self, operation: Operation) -> Iterator[None]:
        with _track_active(self.operations_active.labels(operation), "operation_metrics"), _track_outcome(
            self.operations, self.operation_duration, (operation,), "operation_metrics",
        ):
            yield

    def postgres_operation(self, operation: DatabaseOperation) -> AbstractContextManager[None]:
        return _track_outcome(self.dependency_requests, self.dependency_duration, ("postgres", operation), "db_metrics")

    def jira_operation(
        self, operation: Literal["capture", "check_assignment", "apply_assignment", "observe_assignment"],
    ) -> AbstractContextManager[None]:
        return _track_outcome(self.dependency_requests, self.dependency_duration, ("jira", operation), "jira_metrics")


class JsonFormatter(logging.Formatter):
    def __init__(self, config: AppConfig) -> None:
        super().__init__()
        self.config = config

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "loggerName": record.name,
            "service": self.config.service,
            "env": self.config.environment,
            "event": getattr(record, "event", "runtime"),
            "message": record.getMessage(),
        }
        for key in ("requestId", "traceId", "spanId", "method", "url", "requestHttpVersion", "responseStatus",
                    "responseTime", "failureType", "failureReason", "location", "drainTimeoutSeconds", "activeTasks"):
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        if record.exc_info and record.exc_info[0] is not None:
            payload["exception"] = {
                "type": record.exc_info[0].__name__,
                "frames": [
                    {"file": Path(frame.filename).name, "line": frame.lineno, "function": frame.name}
                    for frame in extract_tb(record.exc_info[2], limit=20)
                ],
            }
        return json.dumps(payload)


def configure_logging(config: AppConfig) -> None:
    stream = logging.StreamHandler()
    stream.setFormatter(JsonFormatter(config))
    logging.basicConfig(level=logging.INFO, handlers=[stream], force=True)


class ObserveRequests:
    def __init__(self, app: ASGIApp, metrics: Metrics, tracer: Tracer) -> None:
        self.app = app
        self.metrics = metrics
        self.tracer = tracer

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope["path"] in MONITOR_PATHS:
            try:
                await self.app(scope, receive, send)
            except Exception:
                LOGGER.exception("Probe or metrics request failed", extra={
                    "event": "monitoring_request_failed", "url": scope["path"], "responseStatus": 500,
                    "failureType": "http_error", "failureReason": "Monitoring request failed", "location": "http",
                })
                raise
            return

        request_id = uuid4().hex
        method = scope["method"] if scope["method"] in HTTP_METHODS else "OTHER"
        status = 500
        start = perf_counter()

        async def send_with_request_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        with _track_active(self.metrics.requests_active, "request_metrics"), self.tracer.start_as_current_span(
            "http.server", kind=SpanKind.SERVER, record_exception=False, set_status_on_exception=False,
        ) as span:
            try:
                await self.app(scope, receive, send_with_request_id)
            finally:
                route = getattr(scope.get("route"), "path", "unmatched")
                duration = perf_counter() - start
                try:
                    self.metrics.requests.labels(method, route, str(status)).inc()
                    self.metrics.request_duration.labels(method, route, str(status)).observe(duration)
                except Exception:
                    _metric_failure("request_metrics")
                span.update_name(f"{method} {route}")
                span.set_attributes({"http.request.method": method, "http.route": route,
                                     "http.response.status_code": status})
                context = span.get_span_context()
                fields = {
                    "event": "http",
                    "requestId": request_id,
                    "traceId": f"{context.trace_id:032x}",
                    "spanId": f"{context.span_id:016x}",
                    "method": method,
                    "url": route,
                    "requestHttpVersion": scope["http_version"],
                    "responseStatus": status,
                    "responseTime": round(duration * 1000, 3),
                }
                if status >= 500:
                    span.set_status(StatusCode.ERROR)
                    fields.update(failureType="http_error", failureReason="Request failed", location="http")
                    LOGGER.error("HTTP request ended with a server error", extra=fields)
                else:
                    LOGGER.info("HTTP request", extra=fields)
