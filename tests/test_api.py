import json
import logging
import signal

import httpx
import pytest
import uvicorn
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from itera.api import ReviewServer, create_app
from itera.config import AppConfig, ConfigError
from itera.telemetry import JsonFormatter


TEST_TOKEN = "synthetic-reviewer-token-for-tests"
AUTH = {"Authorization": f"Bearer {TEST_TOKEN}"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def local_config():
    return AppConfig.load({"APP_ENV": "local", "ITERA_REVIEW_TOKEN": TEST_TOKEN})


@pytest.mark.parametrize(("settings", "invalid"), [
    ({}, "APP_ENV"),
    ({"APP_ENV": "local"}, "ITERA_REVIEW_TOKEN"),
    ({"APP_ENV": "local", "ITERA_REVIEW_TOKEN": "private-invalid-value"}, "ITERA_REVIEW_TOKEN"),
    ({"APP_ENV": "production", "ITERA_REVIEW_TOKEN": TEST_TOKEN}, "APP_ENV"),
    ({"APP_ENV": "local", "ITERA_REVIEW_TOKEN": TEST_TOKEN, "APP_HOST": "0.0.0.0"}, "APP_HOST"),
])
def test_config_fails_closed_and_redacts_invalid_values(settings, invalid):
    with pytest.raises(ConfigError, match=invalid) as error:
        AppConfig.load(settings)
    assert "private-invalid-value" not in str(error.value)
    assert TEST_TOKEN not in str(error.value)


@pytest.mark.anyio
async def test_probes_reflect_startup_and_drain_without_requiring_auth():
    app = create_app(local_config())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/health/startup")).json() == {"status": "starting", "probe": "startup"}
        assert (await client.get("/health/ready")).status_code == 503
        assert (await client.get("/health/live")).json() == {"status": "ok", "probe": "liveness"}

        async with app.router.lifespan_context(app):
            assert (await client.get("/health/startup")).status_code == 200
            assert (await client.get("/health/ready")).json() == {"status": "ok", "probe": "readiness"}
            server = ReviewServer(uvicorn.Config(app, log_config=None), app.state.review, app.state.metrics)
            server.handle_exit(signal.SIGTERM, None)
            assert (await client.get("/health/ready")).status_code == 503
            assert (await client.get("/health/live")).status_code == 200
            assert (await client.get("/api/snapshot", headers=AUTH)).status_code == 503


@pytest.mark.anyio
async def test_fixture_review_api_rejects_unauthorized_requests_and_never_changes_the_snapshot():
    app = create_app(local_config())
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        unauthorized = await client.get("/api/snapshot", headers={"Authorization": "Bearer wrong"})
        assert unauthorized.status_code == 401
        assert unauthorized.headers["WWW-Authenticate"] == "Bearer"
        assert (await client.post("/api/plans", json={})).status_code == 401

        snapshot = (await client.get("/api/snapshot", headers=AUTH)).json()
        weighted = (await client.post("/api/plans", headers=AUTH, json={})).json()
        scenario = (await client.post("/api/scenarios", headers=AUTH, json={"unavailable": ["asha"]})).json()

        assert snapshot["source"] == "fixture"
        assert len(snapshot["issues"]) == 30
        assert weighted["assignments"][0]["ranking"]["score"]
        assert weighted["proposed_points"] == "22"
        assert len(scenario["scenario"]["reassignments"]) == 2
        assert (await client.get("/api/snapshot", headers=AUTH)).json() == snapshot
        assert (await client.get("/api/readiness", headers=AUTH)).json()["status"] == "needs_review"


@pytest.mark.anyio
async def test_invalid_request_errors_do_not_reflect_raw_input():
    app = create_app(local_config())
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        invalid = await client.post("/api/plans", headers=AUTH, json={"strategy": "private-raw-value"})
        unknown = await client.post("/api/scenarios", headers=AUTH, json={"urgent": ["ITER-999"]})
        absent = await client.get("/api/assignees/ITER-999", headers=AUTH)

    assert invalid.status_code == 422
    assert invalid.json() == {"detail": "Invalid review request"}
    assert unknown.status_code == 422
    assert "ITER-999" not in unknown.text
    assert absent.status_code == 404


@pytest.mark.anyio
async def test_metrics_and_json_logs_use_bounded_routes_and_correlate_to_a_trace(caplog):
    config = local_config()
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    app = create_app(config, tracer_provider=provider)
    with caplog.at_level(logging.INFO):
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            response = await client.get("/api/assignees/ITER-9?private=do-not-log", headers=AUTH)
            await client.post("/api/scenarios", headers=AUTH, json={"urgent": ["ITER-999"]})
            await client.get("/health/ready")
            scrape = (await client.get("/metrics")).text
            spans = exporter.get_finished_spans()

    assert len(spans) == 2
    assert spans[0].attributes["http.route"] == "/api/assignees/{issue_key}"
    assert 'http_server_requests_total{method="GET",route="/api/assignees/{issue_key}",status_code="200"} 1.0' in scrape
    assert 'application_operations_total{operation="scenario",outcome="rejected"} 1.0' in scrape
    assert 'http_server_requests_in_flight 0.0' in scrape
    assert 'application_build_info{commit="unknown",version="dev"} 1.0' in scrape
    assert "/health/ready" not in scrape and "/metrics" not in scrape and "ITER-9" not in scrape
    record = next(record for record in caplog.records
                  if getattr(record, "requestId", None) == response.headers["X-Request-ID"])
    event = json.loads(JsonFormatter(config).format(record))
    assert event["url"] == "/api/assignees/{issue_key}"
    assert event["traceId"] == f"{spans[0].context.trace_id:032x}"
    assert "private" not in json.dumps(event)


@pytest.mark.anyio
async def test_metrics_failure_does_not_interfere_with_a_plan(monkeypatch, caplog):
    def broken_metric(*args):
        raise RuntimeError("private diagnostic details")

    cfg = local_config()
    app = create_app(cfg)
    monkeypatch.setattr(app.state.metrics.operations, "labels", broken_metric)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        assert (await client.post("/api/plans", headers=AUTH, json={})).status_code == 200

    record = next(item for item in caplog.records if getattr(item, "event", None) == "metrics_update_failed")
    event = json.loads(JsonFormatter(cfg).format(record))
    assert event["exception"]["type"] == "RuntimeError"
    assert "private diagnostic details" not in json.dumps(event)
