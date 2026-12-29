import asyncio
import os
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest

from itera.api import create_app
from itera.config import AppConfig, ConfigError
from itera.fixtures import demo_snapshot
from itera.planner import plan_weighted
from itera.review_store import ReviewStore, StoreUnavailable
from itera.reviews import ReviewRequest, ReviewRun, build_review
from itera.telemetry import Metrics


TEST_TOKEN = "synthetic-reviewer-token-for-tests"
AUTH = {"Authorization": f"Bearer {TEST_TOKEN}"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def migrated_postgres():
    if os.environ.get("ITERA_TEST_POSTGRES") != "1":
        pytest.skip("requires the migrated PostgreSQL test database")
    return AppConfig.load({**os.environ, "APP_ENV": "local", "ITERA_REVIEW_TOKEN": TEST_TOKEN})


def test_partial_db_configuration_fails_closed_and_redacts_password():
    with pytest.raises(ConfigError, match="DB_NAME") as error:
        AppConfig.load({"APP_ENV": "local", "ITERA_REVIEW_TOKEN": TEST_TOKEN, "DB_PASSWORD": "private-value"})
    assert "private-value" not in str(error.value)


def test_versioned_diff_keeps_exact_assignee_changes_and_points():
    snapshot = demo_snapshot()
    result = plan_weighted(snapshot)
    run = build_review(snapshot, ReviewRequest(), result, {})

    assert run.version == 1
    assert run.diff
    assert len(run.diff) == len(result.assignments)
    assert run == ReviewRun.model_validate_json(run.model_dump_json())


@pytest.mark.anyio
async def test_unconfigured_review_store_leaves_transient_planning_available():
    cfg = AppConfig.load({"APP_ENV": "local", "ITERA_REVIEW_TOKEN": TEST_TOKEN})
    app = create_app(cfg)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        assert (await client.post("/api/plans", headers=AUTH, json={})).status_code == 200
        assert (await client.post("/api/reviews", json={})).status_code == 401
        assert (await client.post("/api/reviews", headers=AUTH, json={})).status_code == 503


@pytest.mark.anyio
async def test_configured_review_service_requires_the_migrated_schema(monkeypatch):
    cfg = AppConfig.load({
        "APP_ENV": "local", "ITERA_REVIEW_TOKEN": TEST_TOKEN, "DB_HOST": "127.0.0.1",
        "DB_NAME": "itera", "DB_USER": "itera_app", "DB_PASSWORD": "simulated-not-a-secret",
    })

    def unavailable(store):
        raise StoreUnavailable("Review database unavailable")

    monkeypatch.setattr(ReviewStore, "check_schema", unavailable)
    app = create_app(cfg)
    with pytest.raises(StoreUnavailable):
        async with app.router.lifespan_context(app):
            pytest.fail("startup should fail before routing traffic")


@pytest.mark.anyio
async def test_a_migrated_review_survives_service_restart_and_keeps_its_original_diff(migrated_postgres):
    app = create_app(migrated_postgres)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        assert (await client.get("/health/ready")).json()["checks"] == {"database": "ok"}
        assert (await client.get(f"/api/reviews/{uuid4()}", headers=AUTH)).status_code == 404
        response = await client.post("/api/reviews", headers=AUTH, json={"scenario": {"unavailable": ["asha"]}})
        assert response.status_code == 201
        original = response.json()
        assert original["snapshot"]["source"] == "fixture"
        assert original["diff"]

    path = f"/api/reviews/{UUID(original['review_id'])}"
    restarted = create_app(migrated_postgres)
    async with restarted.router.lifespan_context(restarted), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=restarted), base_url="http://test",
    ) as client:
        assert (await client.get(path)).status_code == 401
        assert (await client.get(path, headers=AUTH)).json() == original
        assert (await client.get(f"{path}/diff", headers=AUTH)).json()["diff"] == original["diff"]
        events = (await client.get(f"{path}/audit", headers=AUTH)).json()["events"]
        assert [(event["version"], event["sequence"], event["action"]) for event in events] == [(1, 1, "review_created")]
        assert 'dependency="postgres",operation="read_review",outcome="success"' in (await client.get("/metrics")).text


def test_runtime_role_can_append_reviews_but_cannot_modify_schema_or_old_rows(migrated_postgres):
    database = migrated_postgres.database
    assert database is not None
    with psycopg.connect(host=database.host, port=database.port, dbname=database.name,
                         user=database.user, password=database.password.get_secret_value(), connect_timeout=3) as connection:
        row = connection.execute(
            "SELECT has_table_privilege('public.itera_review_run', 'INSERT'), "
            "has_table_privilege('public.itera_review_run', 'UPDATE'), "
            "has_table_privilege('public.itera_review_event', 'DELETE'), has_schema_privilege('public', 'CREATE')"
        ).fetchone()
    assert row == (True, False, False, False)

    snapshot = demo_snapshot()
    store = ReviewStore(database, Metrics(migrated_postgres))
    run = build_review(snapshot, ReviewRequest(), plan_weighted(snapshot), {})
    store.insert(run)
    with pytest.raises(StoreUnavailable):
        store.insert(run)
    assert store.get(run.review_id) == run
    assert len(store.audit(run.review_id)) == 1


def test_failed_audit_insert_rolls_back_the_review_row(migrated_postgres, monkeypatch):
    class FailAuditConnection(psycopg.Connection):
        def execute(self, query, params=None, **kwargs):
            if query.startswith("INSERT INTO public.itera_review_event"):
                raise psycopg.OperationalError("synthetic failure after inserting the review")
            return super().execute(query, params, **kwargs)

    snapshot = demo_snapshot()
    database = migrated_postgres.database
    assert database is not None
    store = ReviewStore(database, Metrics(migrated_postgres))
    run = build_review(snapshot, ReviewRequest(), plan_weighted(snapshot), {})
    with monkeypatch.context() as patch:
        patch.setattr(psycopg, "connect", FailAuditConnection.connect)
        with pytest.raises(StoreUnavailable):
            store.insert(run)

    assert store.get(run.review_id) is None
    assert not store.audit(run.review_id)


@pytest.mark.anyio
async def test_revision_preserves_previous_diff_and_rejection_is_idempotent(migrated_postgres):
    app = create_app(migrated_postgres)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        initial = (await client.post("/api/reviews", headers=AUTH, json={"strategy": "rebalanced"})).json()
        path = f"/api/reviews/{initial['review_id']}"
        revision = {"version": 1, "request": {"scenario": {"unavailable": ["asha"]}}}
        assert (await client.post(f"{path}/revise", json=revision)).status_code == 401
        updated = await client.post(f"{path}/revise", headers=AUTH, json=revision)
        assert updated.status_code == 201
        assert updated.json()["version"] == 2
        assert updated.json()["diff"] != initial["diff"]
        assert (await client.get(f"{path}/diff?version=1", headers=AUTH)).json()["diff"] == initial["diff"]
        assert (await client.post(f"{path}/reject", headers=AUTH, json={"version": 1})).status_code == 409

        for _ in range(2):
            rejected = await client.post(f"{path}/reject", headers=AUTH, json={"version": 2})
            assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
        assert (await client.post(f"{path}/revise", headers=AUTH, json={**revision, "version": 2})).status_code == 409
        events = (await client.get(f"{path}/audit", headers=AUTH)).json()["events"]
        assert [(item["version"], item["sequence"], item["action"]) for item in events] == [
            (1, 1, "review_created"), (2, 1, "review_revised"), (2, 2, "review_rejected")
        ]

        saved_view = await client.get(f"/review/workspace?review_id={initial['review_id']}", headers=AUTH)
        assert saved_view.status_code == 200 and "Version 2 · Rejected" in saved_view.text
        assert "Reject review" not in saved_view.text
        export = (await client.get(f"/review/export?review_id={initial['review_id']}&version=1", headers=AUTH)).json()
        assert export["dry_run"] is True and export["version"] == 1 and export["diff"] == initial["diff"]


@pytest.mark.anyio
async def test_concurrent_rejection_and_revision_only_commit_one_transition(migrated_postgres):
    app = create_app(migrated_postgres)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        initial = (await client.post("/api/reviews", headers=AUTH, json={"strategy": "rebalanced"})).json()
        path = f"/api/reviews/{initial['review_id']}"
        reject, revise = await asyncio.gather(
            client.post(f"{path}/reject", headers=AUTH, json={"version": 1}),
            client.post(f"{path}/revise", headers=AUTH, json={"version": 1, "request": {"strategy": "weighted"}}),
        )

        assert (reject.status_code, revise.status_code) in {(200, 409), (409, 201)}
        events = (await client.get(f"{path}/audit", headers=AUTH)).json()["events"]
        assert len(events) == 2
