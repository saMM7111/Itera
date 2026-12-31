import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from mcp.types import CallToolResult, TextContent

from itera.jira import (
    JiraIssueChanged,
    JiraReadError,
    JiraScope,
    _response_data,
    capture_jira,
    read_snapshot,
    verify_issue_freshness,
)
from itera.snapshot import Issue, Snapshot


def jira_scope():
    return JiraScope(
        site="example.atlassian.net",
        project_key="ITER",
        board_id=1,
        budget_points=20,
        members=(),
        estimate_field_id="customfield_10020",
        estimate_field_name="Story points",
    )


def jira_issue(key, **fields):
    return {"key": key, "fields": {
        "summary": "Synthetic work item",
        "updated": "2026-12-22T21:49:56.028+0530",
        "status": {"statusCategory": {"key": "new"}},
        "issuelinks": [],
        **fields,
    }}


def search_page(*issues, cursor=None):
    return {"issues": {
        "nodes": issues,
        "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
    }}


def sprint_details(project="ITER"):
    return {
        "board": {"location": {"projectKey": project}},
        "resolvedSprint": {"id": 2, "name": "Test sprint", "state": "active"},
    }


@pytest.mark.parametrize("estimate", [1.25, {"id": "customfield_10020", "value": 1.25}])
def test_capture_reads_mcp_pages_and_maps_jira_data(monkeypatch, estimate):
    real_client = httpx.AsyncClient
    calls = []

    def transport(request):
        assert request.url.host == "mcp.atlassian.com"
        assert request.headers["Authorization"].startswith("Basic ")
        message = json.loads(request.content)
        if message["method"] == "initialize":
            result = {
                "protocolVersion": message["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "Synthetic Atlassian MCP", "version": "1"},
            }
        elif message["method"] == "notifications/initialized":
            return httpx.Response(202)
        elif message["method"] == "tools/list":
            result = {"tools": [
                {"name": name, "inputSchema": {"type": "object"}}
                for name in ("getJiraBoardSprintData", "searchJiraIssuesUsingJql")
            ]}
        else:
            assert message["method"] == "tools/call"
            name = message["params"]["name"]
            args = message["params"]["arguments"]
            calls.append((name, args))
            assert args["cloudId"] == "example.atlassian.net"
            if name == "getJiraBoardSprintData":
                result = {"content": [{"type": "text", "text": json.dumps({"data": sprint_details()})}]}
            else:
                assert name == "searchJiraIssuesUsingJql"
                assert "customfield_10020" in args["fields"]
                assert "components" in args["fields"]
                if "sprint = 2" in args["jql"] and "nextPageToken" not in args:
                    page = search_page(jira_issue("ITER-1", customFields={"Story points": estimate},
                                                  components=[{"name": "API"}]), cursor="next")
                elif args.get("nextPageToken") == "next":
                    page = search_page(jira_issue("ITER-2", components=[{"name": "API"}, {"name": "Web"}]))
                else:
                    page = search_page(jira_issue("ITER-3", issuelinks=[
                        {"type": {"name": "Blocks"}, "inwardIssue": {"key": "OTHER-4"}},
                        {"type": {"name": "Blocks"}, "outwardIssue": {"key": "ITER-5"}},
                    ]))
                result = {"content": [], "structuredContent": page}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(transport), **kwargs)
    )
    snapshot = asyncio.run(capture_jira(jira_scope(), "test@example.invalid", "mock-token"))

    assert snapshot.source == "jira"
    assert snapshot.sprint_name == "Test sprint"
    assert len(calls) == 4
    first, second, backlog = snapshot.issues
    assert first.points == Decimal("1.25")
    assert first.component == "API"
    assert first.state == "todo"
    assert second.points is None
    assert second.component is None
    assert backlog.state == "backlog"
    assert backlog.blockers == ("OTHER-4",)


def test_snapshot_rejects_an_estimate_from_a_different_field():
    async def call(name, args):
        if name == "getJiraBoardSprintData":
            return sprint_details()
        return search_page(jira_issue("ITER-1", customFields={
            "Story points": {"id": "customfield_10021", "value": 5},
        }))

    with pytest.raises(JiraReadError, match="estimate that does not match the configured field"):
        asyncio.run(read_snapshot(jira_scope(), call))


@pytest.mark.parametrize(("records", "error"), [
    ([jira_issue("OTHER-1")], "outside the configured project"),
    ([jira_issue("ITER-1"), jira_issue("ITER-1")], "duplicate issue"),
    ([], "pagination did not advance"),
])
def test_snapshot_rejects_unsafe_search_pages(records, error):
    async def call(name, args):
        if name == "getJiraBoardSprintData":
            return sprint_details()
        return search_page(*records, cursor="same")

    with pytest.raises(JiraReadError, match=error):
        asyncio.run(read_snapshot(jira_scope(), call))


def test_snapshot_rejects_a_repeating_cursor_even_when_issue_keys_are_distinct():
    async def call(name, args):
        if name == "getJiraBoardSprintData":
            return sprint_details()
        key = "ITER-2" if args.get("nextPageToken") == "same" else "ITER-1"
        return search_page(jira_issue(key), cursor="same")

    with pytest.raises(JiraReadError, match="pagination did not advance"):
        asyncio.run(read_snapshot(jira_scope(), call))


def test_board_project_mismatch_stops_before_search():
    async def call(name, args):
        assert name == "getJiraBoardSprintData"
        return sprint_details(project="OTHER")

    with pytest.raises(JiraReadError, match="board does not belong"):
        asyncio.run(read_snapshot(jira_scope(), call))


def captured_jira_issue():
    return Snapshot(
        source="jira", project_key="ITER", sprint_name="Test sprint", captured_at=datetime.now(UTC),
        budget_points=20, members=(), issues=(Issue(
            key="ITER-1", summary="Synthetic work item", updated_at="2026-12-22T21:49:56.028+05:30",
            points=3, state="todo",
        ),),
    )


@pytest.mark.parametrize("structured", [False, True])
def test_issue_freshness_checks_the_exact_ticket_with_a_direct_read(structured):
    captured = captured_jira_issue()

    async def call(name, args):
        assert name == "getJiraIssue"
        assert args == {
            "cloudId": "example.atlassian.net", "issueIdOrKey": "ITER-1", "view": "full",
            "fields": ["project", "assignee", "updated", "status"],
        }
        issue = jira_issue("ITER-1", project={"key": "ITER"}, assignee=None)
        return {"issues": {"nodes": [issue]}} if structured else issue

    assert asyncio.run(verify_issue_freshness(jira_scope(), captured, "ITER-1", call)) == captured.issues[0]


@pytest.mark.parametrize("changes", [
    {"updated": "2026-12-22T21:49:56.029+0530"},
    {"assignee": {"accountId": "someone-else"}},
    {"status": {"statusCategory": {"key": "done"}}},
])
def test_issue_freshness_refuses_changed_state(changes):
    async def call(name, args):
        fields = {"project": {"key": "ITER"}, "assignee": None, **changes}
        return jira_issue("ITER-1", **fields)

    with pytest.raises(JiraIssueChanged, match="changed after capture"):
        asyncio.run(verify_issue_freshness(jira_scope(), captured_jira_issue(), "ITER-1", call))


@pytest.mark.parametrize(("key", "fields", "message"), [
    ("OTHER-1", {"project": {"key": "OTHER"}, "assignee": None}, "outside the requested project"),
    ("ITER-1", {"project": {"key": "ITER"}}, "incomplete issue state"),
    ("ITER-1", {"project": {"key": "ITER"}, "assignee": None, "updated": "2026-12-22T21:49+0530"}, "rounded"),
])
def test_issue_freshness_refuses_mismatched_or_incomplete_responses(key, fields, message):
    async def call(name, args):
        return jira_issue(key, **fields)

    with pytest.raises(JiraReadError, match=message):
        asyncio.run(verify_issue_freshness(jira_scope(), captured_jira_issue(), "ITER-1", call))


def test_issue_freshness_refuses_other_sources_and_unknown_issues_before_reading():
    async def call(name, args):
        pytest.fail("Unknown or out-of-scope issues must not reach Jira")

    captured = captured_jira_issue()
    with pytest.raises(JiraReadError, match="must match the configured project"):
        asyncio.run(verify_issue_freshness(jira_scope(), captured.model_copy(update={"source": "fixture"}), "ITER-1", call))
    with pytest.raises(JiraReadError, match="Select an issue"):
        asyncio.run(verify_issue_freshness(jira_scope(), captured, "ITER-2", call))


def test_credential_errors_hide_jira_response_content():
    result = CallToolResult(isError=True, content=[TextContent(type="text", text="private details")])

    with pytest.raises(JiraReadError, match="^Atlassian rejected a Jira read") as error:
        _response_data(result)
    assert "private details" not in str(error.value)


def test_jira_credentials_are_required_before_connecting():
    with pytest.raises(JiraReadError, match="JIRA_EMAIL and JIRA_API_TOKEN"):
        asyncio.run(capture_jira(jira_scope(), "", ""))


@pytest.mark.parametrize("failure", [401, 429, None])
def test_transport_failure_never_returns_a_partial_snapshot(monkeypatch, failure):
    real_client = httpx.AsyncClient

    def transport(request):
        if failure is None:
            raise httpx.ReadTimeout("Synthetic timeout", request=request)
        return httpx.Response(failure, text="Internal details")

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(transport), **kwargs)
    )
    with pytest.raises(JiraReadError, match="Could not complete the Atlassian MCP read"):
        asyncio.run(capture_jira(jira_scope(), "test@example.invalid", "mock-token"))
