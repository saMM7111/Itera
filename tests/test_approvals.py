import asyncio
import os
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from pydantic import SecretStr

from itera.api import create_app
from itera.approvals import ApprovalAuthority, AuthorizationRejected, check_binding, create_grant
from itera.config import AppConfig, ConfigError
from itera.fixtures import demo_snapshot
from itera.planner import plan_weighted
from itera.review_store import ReviewStore
from itera.reviews import ReviewRequest, build_review


TOKEN = "synthetic-reviewer-token-for-tests"
SIGNING_SECRET = "separate-synthetic-approval-secret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def postgres_settings():
    if os.environ.get("ITERA_TEST_POSTGRES") != "1":
        pytest.skip("requires the migrated PostgreSQL test database")
    return {**os.environ, "APP_ENV": "local", "ITERA_REVIEW_TOKEN": TOKEN, "ITERA_APPROVAL_SECRET": SIGNING_SECRET}


def test_execution_configuration_requires_a_separate_signing_secret_and_database():
    with pytest.raises(ConfigError, match="approval settings"):
        AppConfig.load({"APP_ENV": "local", "ITERA_REVIEW_TOKEN": TOKEN, "ITERA_FIXTURE_APPLY_ENABLED": "true"})
    with pytest.raises(ConfigError, match="approval settings") as error:
        AppConfig.load({"APP_ENV": "local", "ITERA_REVIEW_TOKEN": TOKEN, "ITERA_APPROVAL_SECRET": SIGNING_SECRET})
    assert SIGNING_SECRET not in str(error.value)


def test_signed_grant_matches_the_exact_scope_and_reviewer(monkeypatch):
    snapshot = demo_snapshot()
    run = build_review(snapshot, ReviewRequest(), plan_weighted(snapshot), {})
    authority = ApprovalAuthority(SecretStr(SIGNING_SECRET))
    grant = create_grant(run)
    authorization = authority.issue(grant)
    assert authority.read(SecretStr(authorization)) == grant
    assert grant.reviewer == "local_reviewer"
    check_binding(grant, run)

    assert run.diff
    changed = run.diff[0].model_copy(update={"after": "changed-owner"})
    with pytest.raises(AuthorizationRejected, match="does not match"):
        check_binding(grant, run.model_copy(update={"diff": (changed, *run.diff[1:])}))
    with pytest.raises(AuthorizationRejected, match="does not match"):
        check_binding(grant.model_copy(update={"project": "OTHER"}), run)
    with pytest.raises(AuthorizationRejected):
        authority.read(SecretStr("unsupported-authorization"))

    monkeypatch.setattr("itera.approvals._now", lambda: datetime.now(UTC) + timedelta(minutes=6))
    with pytest.raises(AuthorizationRejected, match="expired"):
        authority.read(SecretStr(authorization))


async def create_approved_review(client):
    created = await client.post("/api/reviews", headers=AUTH, json={"strategy": "rebalanced"})
    assert created.status_code == 201
    run = created.json()
    path = f"/api/reviews/{run['review_id']}"
    assert (await client.post(f"{path}/approve", json={"version": 1})).status_code == 401
    issued = await client.post(f"{path}/approve", headers=AUTH, json={"version": 1})
    assert issued.status_code == 200 and issued.headers["Cache-Control"] == "no-store"
    return path, run, issued.json()["authorization"]


@pytest.mark.anyio
async def test_fixture_writes_are_off_by_default_and_preview_does_not_consume_grant(postgres_settings, monkeypatch):
    def unexpected_write(*args):
        pytest.fail("Read-only preview cannot execute the fixture adapter")

    monkeypatch.setattr(ReviewStore, "execute_fixture", unexpected_write)
    app = create_app(AppConfig.load({**postgres_settings, "ITERA_FIXTURE_APPLY_ENABLED": "false"}))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        path, run, authorization = await create_approved_review(client)
        payload = {"version": 1, "authorization": authorization}
        for _ in range(2):
            preview = await client.post(f"{path}/apply", headers=AUTH, json=payload)
            assert preview.status_code == 200 and preview.json()["dry_run"] is True
            assert preview.json()["diff"] == run["diff"]
        disabled = await client.post(f"{path}/apply", headers=AUTH, json={**payload, "dry_run": False})
        assert disabled.status_code == 403
        audit = (await client.get(f"{path}/audit", headers=AUTH)).json()["events"]
        assert [item["action"] for item in audit] == ["review_created", "review_approved"]


@pytest.mark.anyio
async def test_two_executions_cannot_consume_the_same_grant_and_original_is_preserved(postgres_settings):
    app = create_app(AppConfig.load({**postgres_settings, "ITERA_FIXTURE_APPLY_ENABLED": "true"}))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        path, run, authorization = await create_approved_review(client)
        payload = {"version": 1, "authorization": authorization, "dry_run": False}
        assert (await client.post(f"{path}/apply", json=payload)).status_code == 401
        left, right = await asyncio.gather(*(
            client.post(f"{path}/apply", headers=AUTH, json=payload) for _ in range(2)
        ))
        assert sorted([left.status_code, right.status_code]) == [200, 409]
        recorded = (left if left.status_code == 200 else right).json()
        assert recorded["source"] == "fixture" and recorded["status"] == "simulated"
        owners = {item["key"]: item["assignee_id"] for item in recorded["snapshot"]["issues"]}
        assert all(owners[item["issue_key"]] == item["after"] for item in run["diff"])
        assert (await client.get("/api/snapshot", headers=AUTH)).json() == run["snapshot"]
        assert (await client.get(path, headers=AUTH)).json()["status"] == "simulated"
        execution = (await client.get(f"{path}/execution", headers=AUTH)).json()
        assert execution["snapshot"] == recorded["snapshot"]
        assert execution["version"] == 1 and execution["completed_at"]
        audit = (await client.get(f"{path}/audit", headers=AUTH)).json()["events"]
        assert [item["action"] for item in audit] == ["review_created", "review_approved", "fixture_applied"]


@pytest.mark.anyio
async def test_changed_fixture_and_new_review_version_invalidate_authorization(postgres_settings):
    app = create_app(AppConfig.load({**postgres_settings, "ITERA_FIXTURE_APPLY_ENABLED": "true"}))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        path, run, authorization = await create_approved_review(client)
        payload = {"version": 1, "authorization": authorization, "dry_run": False}
        original = app.state.review.snapshot
        edited_key = run["diff"][0]["issue_key"]
        edited = tuple(issue.model_copy(update={"summary": "Edited during review"})
                       if issue.key == edited_key else issue for issue in original.issues)
        app.state.review.snapshot = original.model_copy(update={"issues": edited})
        assert (await client.post(f"{path}/apply", headers=AUTH, json=payload)).status_code == 409

        revised = await client.post(f"{path}/revise", headers=AUTH, json={
            "version": 1, "request": {"scenario": {"unavailable": ["asha"]}},
        })
        assert revised.status_code == 201 and revised.json()["status"] == "pending"
        assert (await client.post(f"{path}/apply", headers=AUTH, json=payload)).status_code == 409
