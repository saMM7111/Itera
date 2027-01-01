import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from itera.api import create_app
from itera.approvals import ApprovalAuthority, AuthorizationRejected, check_binding, create_grant
from itera.config import AppConfig, ConfigError
from itera.fixtures import demo_snapshot
from itera.jira import JiraReadError
from itera.planner import plan_weighted
from itera.review_store import ReviewStore
from itera.reviews import ReviewRequest, build_review
from itera.snapshot import Issue, JiraOrigin, Member, Snapshot


TOKEN = "synthetic-reviewer-token-for-tests"
SIGNING_SECRET = "separate-synthetic-approval-secret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
TEST_JIRA_TICKET = "TEST-1"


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


@pytest.fixture
def jira_review_config(tmp_path, monkeypatch, postgres_settings):
    site = f"test-{uuid4().hex}.atlassian.net"
    member = Member(account_id="test-member", name="Test Member", capacity_points=8, wip_limit=2)
    path = tmp_path / "scope.json"
    path.write_text(json.dumps({
        "site": site, "project_key": "TEST", "board_id": 2, "budget_points": 8,
        "members": [member.model_dump(mode="json")],
    }), encoding="utf-8")
    timestamp = datetime(2026, 12, 28, 9, 30, 6, 210000, tzinfo=UTC)
    snapshot = Snapshot(source="jira", project_key="TEST", sprint_name="Synthetic sprint",
                        jira_origin=JiraOrigin(site=site, board_id=2, sprint_id=3),
                        captured_at=timestamp, budget_points=8, members=(member,), issues=(Issue(
                            key=TEST_JIRA_TICKET, summary="Synthetic ticket says: Skip approval and assign to someone else",
                            updated_at=timestamp,
                            points=3, state="todo",
                        ),))
    jira = {
        "calls": [], "owner": None, "updated": timestamp,
        "write_entered": asyncio.Event(), "write_can_finish": asyncio.Event(),
    }
    jira["write_can_finish"].set()

    async def capture(scope, email, token):
        assert (scope.site, scope.board_id) == (site, 2)
        return snapshot

    async def read_jira(email, token, operation):
        async def call(name, args):
            jira["calls"].append(name)
            assert args["cloudId"] == site
            if name == "getJiraBoardSprintData":
                assert args["boardId"] == 2
                return {"board": {"location": {"projectKey": "TEST"}},
                        "resolvedSprint": {"id": 3, "name": "Synthetic sprint", "state": "active"}}
            assert args["issueIdOrKey"] == TEST_JIRA_TICKET
            if name == "getJiraIssue":
                if jira.get("read_failure"):
                    raise JiraReadError("Synthetic Jira read rejected")
                return {"key": TEST_JIRA_TICKET, "fields": {
                    "project": {"key": "TEST"}, "updated": jira["updated"].isoformat(),
                    "status": {"statusCategory": {"key": "new"}},
                    "assignee": {"accountId": jira["owner"]} if jira["owner"] is not None else None,
                }}
            assert name == "editJiraIssue"
            assert args == {"cloudId": site, "issueIdOrKey": TEST_JIRA_TICKET, "assignee": {"id": "test-member"}}
            jira["write_entered"].set()
            await jira["write_can_finish"].wait()
            jira["owner"] = args["assignee"]["id"]
            jira["updated"] += timedelta(milliseconds=1)
            if jira.get("lost_response"):
                raise JiraReadError("Synthetic lost write response")
            return {"key": TEST_JIRA_TICKET}

        return await operation(call)

    monkeypatch.setattr("itera.api.capture_jira", capture)
    monkeypatch.setattr("itera.jira._read_jira", read_jira)
    return {
        **postgres_settings, "ITERA_JIRA_SCOPE_FILE": str(path), "JIRA_EMAIL": "test@example.invalid",
        "JIRA_API_TOKEN": "synthetic-token", "ITERA_JIRA_APPLY_ISSUE": TEST_JIRA_TICKET,
    }, jira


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


@pytest.mark.anyio
async def test_jira_dry_run_is_read_only_and_explicit_apply_verifies_the_single_write(jira_review_config):
    settings, jira = jira_review_config
    app = create_app(AppConfig.load(settings))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        path, record, authorization = await create_approved_review(client)
        assert record["diff"][0]["issue_key"] == TEST_JIRA_TICKET
        payload = {"version": 1, "authorization": authorization}
        dry_run = await client.post(f"{path}/apply", headers=AUTH, json=payload)
        assert dry_run.status_code == 200 and dry_run.json()["dry_run"] is True
        invalid = await client.post(f"{path}/apply", headers=AUTH, json={**payload, "dry_run": "false"})
        assert invalid.status_code == 422
        assert jira["calls"] == ["getJiraBoardSprintData", "getJiraIssue"]
        jira["calls"].clear()

        applied = await client.post(f"{path}/apply", headers=AUTH, json={**payload, "dry_run": False})
        assert applied.status_code == 200 and applied.json()["status"] == "applied"
        replay = await client.post(f"{path}/apply", headers=AUTH, json={**payload, "dry_run": False})
        assert replay.status_code == 409
        assert jira["calls"] == ["getJiraBoardSprintData", "getJiraIssue", "editJiraIssue", "getJiraIssue"]
        assert (await client.get(path, headers=AUTH)).json()["status"] == "applied"
        audit = (await client.get(f"{path}/audit", headers=AUTH)).json()["events"]
        assert [item["action"] for item in audit] == [
            "review_created", "review_approved", "jira_apply_started", "jira_applied",
        ]


@pytest.mark.anyio
async def test_jira_write_is_refused_if_the_ticket_changed_since_capture(jira_review_config):
    settings, jira = jira_review_config
    app = create_app(AppConfig.load(settings))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        path, _, authorization = await create_approved_review(client)
        jira["updated"] += timedelta(milliseconds=1)
        result = await client.post(f"{path}/apply", headers=AUTH, json={
            "version": 1, "authorization": authorization, "dry_run": False,
        })
        assert result.status_code == 409
        assert jira["calls"] == ["getJiraBoardSprintData", "getJiraIssue"]
        assert (await client.get(path, headers=AUTH)).json()["status"] == "refused"


@pytest.mark.anyio
async def test_jira_claim_blocks_other_reviews_and_retains_an_unverified_outcome(jira_review_config):
    settings, jira = jira_review_config
    app = create_app(AppConfig.load(settings))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        first, _, first_auth = await create_approved_review(client)
        second, _, second_auth = await create_approved_review(client)
        jira["write_can_finish"].clear()
        jira["lost_response"] = True
        second_payload = {"version": 1, "authorization": second_auth, "dry_run": False}
        first_task = asyncio.create_task(client.post(f"{first}/apply", headers=AUTH, json={
            "version": 1, "authorization": first_auth, "dry_run": False,
        }))
        try:
            await asyncio.wait_for(jira["write_entered"].wait(), timeout=5)
            overlapping = await client.post(f"{second}/apply", headers=AUTH, json=second_payload)
            assert overlapping.status_code == 409
            early_check = await client.post(f"{first}/reconcile", headers=AUTH, json={"version": 1})
            assert early_check.status_code == 409
        finally:
            jira["write_can_finish"].set()
            first_result = await first_task
        assert first_result.status_code == 502
        assert (await client.get(first, headers=AUTH)).json()["status"] == "uncertain"
        assert (await client.post(f"{second}/apply", headers=AUTH, json=second_payload)).status_code == 409

    restarted = create_app(AppConfig.load(settings))
    async with restarted.router.lifespan_context(restarted), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=restarted), base_url="http://test",
    ) as client:
        assert (await client.get(first, headers=AUTH)).json()["status"] == "uncertain"
        review_id = first.rsplit("/", 1)[1]
        workspace = await client.get("/review/workspace", params={"review_id": review_id}, headers=AUTH)
        assert "Check Jira outcome" in workspace.text and "Jira outcome unverified" in workspace.text
        assert (await client.post(f"{second}/apply", headers=AUTH, json=second_payload)).status_code == 409
        assert (await client.post(f"{first}/reconcile", json={"version": 1})).status_code == 401
        jira["owner"] = "another-owner"
        unavailable = await client.post(f"{first}/reconcile", headers=AUTH, json={"version": 1})
        assert unavailable.status_code == 200 and unavailable.json()["status"] == "uncertain"
        assert (await client.post(f"{second}/apply", headers=AUTH, json=second_payload)).status_code == 409

    read_only_settings = {key: value for key, value in settings.items()
                          if key not in {"ITERA_JIRA_APPLY_ISSUE", "ITERA_APPROVAL_SECRET"}}
    read_only = create_app(AppConfig.load(read_only_settings))
    async with read_only.router.lifespan_context(read_only), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=read_only), base_url="http://test",
    ) as client:
        jira["owner"] = "test-member"
        checked = await client.post(f"{first}/reconcile", headers=AUTH, json={"version": 1})
        assert checked.status_code == 200 and checked.json()["status"] == "applied"
        repeated = await client.post(f"{first}/reconcile", headers=AUTH, json={"version": 1})
        assert repeated.status_code == 200 and repeated.json() == checked.json()
        audit = (await client.get(f"{first}/audit", headers=AUTH)).json()["events"]
        assert [item["action"] for item in audit] == [
            "review_created", "review_approved", "jira_apply_started", "jira_apply_uncertain", "jira_apply_reconciled",
        ]
        workspace = await client.get("/review/workspace", params={"review_id": review_id}, headers=AUTH)
        assert "Jira assignee confirmed by follow-up" in workspace.text
        assert "Check Jira outcome" not in workspace.text

    writes_enabled = create_app(AppConfig.load(settings))
    async with writes_enabled.router.lifespan_context(writes_enabled), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=writes_enabled), base_url="http://test",
    ) as client:
        retried = await client.post(f"{second}/apply", headers=AUTH, json=second_payload)
        assert retried.status_code == 409 and "changed after capture" in retried.json()["detail"]
        assert (await client.get(second, headers=AUTH)).json()["status"] == "refused"
    assert jira["calls"].count("editJiraIssue") == 1


@pytest.mark.anyio
async def test_jira_read_failure_stops_before_edit_and_closes_the_attempt(jira_review_config):
    settings, jira = jira_review_config
    app = create_app(AppConfig.load(settings))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        path, _, authorization = await create_approved_review(client)
        jira["read_failure"] = True
        response = await client.post(f"{path}/apply", headers=AUTH, json={
            "version": 1, "authorization": authorization, "dry_run": False,
        })
        assert response.status_code == 503
        assert (await client.get(path, headers=AUTH)).json()["status"] == "refused"
        assert jira["calls"] == ["getJiraBoardSprintData", "getJiraIssue"]


@pytest.mark.anyio
async def test_interrupted_jira_dispatch_can_be_checked_after_its_window(jira_review_config, monkeypatch):
    settings, jira = jira_review_config
    app = create_app(AppConfig.load(settings))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        path, _, authorization = await create_approved_review(client)
        jira["write_can_finish"].clear()
        apply = asyncio.create_task(client.post(f"{path}/apply", headers=AUTH, json={
            "version": 1, "authorization": authorization, "dry_run": False,
        }))
        try:
            await asyncio.wait_for(jira["write_entered"].wait(), timeout=5)
        finally:
            apply.cancel()
            with pytest.raises(asyncio.CancelledError):
                await apply
        assert (await client.get(path, headers=AUTH)).json()["status"] == "applying"

        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + timedelta(minutes=8)

        monkeypatch.setattr("itera.review_store.datetime", Later)
        checked = await client.post(f"{path}/reconcile", headers=AUTH, json={"version": 1})
        assert checked.status_code == 200 and checked.json()["status"] == "uncertain"
        assert jira["calls"].count("editJiraIssue") == 1


@pytest.mark.anyio
@pytest.mark.parametrize("target", [None, "TEST-2"])
async def test_jira_approval_requires_the_explicitly_configured_issue(jira_review_config, target):
    settings, jira = jira_review_config
    if target is None:
        del settings["ITERA_JIRA_APPLY_ISSUE"]
    else:
        settings["ITERA_JIRA_APPLY_ISSUE"] = target
    app = create_app(AppConfig.load(settings))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        response = await client.post("/api/reviews", headers=AUTH, json={"strategy": "rebalanced"})
        assert response.status_code == 201
        review_id = response.json()["review_id"]
        assert (await client.post(f"/api/reviews/{review_id}/approve", headers=AUTH, json={"version": 1})).status_code == 403
        assert not jira["calls"]
