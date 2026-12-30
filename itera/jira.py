"""Capture a project-scoped sprint and backlog through Atlassian MCP."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult, TextContent
from pydantic import AliasPath, AwareDatetime, BaseModel, Field, ValidationError

from .snapshot import Issue, IssueKey, Label, Member, Points, Snapshot, SnapshotRecord


MCP_URL = "https://mcp.atlassian.com/v2/mcp?tools=all"
JiraReader = Callable[[str, dict[str, object]], Awaitable[dict]]


class JiraReadError(Exception):
    """A Jira read failed or returned data that Itera cannot safely interpret."""


class JiraScope(SnapshotRecord):
    site: Annotated[str, Field(pattern=r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.atlassian\.net$")]
    project_key: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]*$")]
    board_id: Annotated[int, Field(gt=0, strict=True)]
    budget_points: Points
    members: tuple[Member, ...]
    estimate_field_id: Annotated[str, Field(pattern=r"^customfield_[0-9]+$")] | None = None
    estimate_field_name: Label | None = None


class SprintDetails(BaseModel):
    board_project: str = Field(validation_alias=AliasPath("board", "location", "projectKey"))
    sprint_id: Annotated[int, Field(gt=0, strict=True, validation_alias=AliasPath("resolvedSprint", "id"))]
    name: Label = Field(validation_alias=AliasPath("resolvedSprint", "name"))
    state: Literal["active"] = Field(validation_alias=AliasPath("resolvedSprint", "state"))


class JiraIssueLink(BaseModel):
    name: str = Field(validation_alias=AliasPath("type", "name"))
    inward_key: IssueKey | None = Field(default=None, validation_alias=AliasPath("inwardIssue", "key"))


class JiraComponent(BaseModel):
    name: Label


class JiraIssueFields(BaseModel):
    summary: Label
    updated: AwareDatetime
    category: Literal["new", "indeterminate", "done"] = Field(
        validation_alias=AliasPath("status", "statusCategory", "key")
    )
    owner: Label | None = Field(default=None, validation_alias=AliasPath("assignee", "accountId"))
    priority: str = Field(default="Medium", validation_alias=AliasPath("priority", "name"))
    components: tuple[JiraComponent, ...] = ()
    issuelinks: tuple[JiraIssueLink, ...]
    custom_fields: dict[str, object] = Field(default_factory=dict, alias="customFields")


class JiraIssueRecord(BaseModel):
    key: IssueKey
    fields: JiraIssueFields


class JiraPageInfo(BaseModel):
    has_next_page: bool = Field(alias="hasNextPage", strict=True)
    end_cursor: str | None = Field(default=None, alias="endCursor", min_length=1)


class JiraIssuePage(BaseModel):
    nodes: tuple[JiraIssueRecord, ...]
    page_info: JiraPageInfo = Field(alias="pageInfo")


def _response_data(result: CallToolResult) -> dict:
    if result.isError:
        raise JiraReadError("Atlassian rejected a Jira read. Check the token scope and Jira access.")
    payload = result.structuredContent
    if payload is None and len(result.content) == 1 and isinstance(result.content[0], TextContent):
        try:
            payload = json.loads(result.content[0].text)
        except ValueError:
            raise JiraReadError("Atlassian returned invalid JSON for the Jira read.") from None
    if isinstance(payload, dict):
        data = payload.get("data", payload)
        if isinstance(data, dict):
            return data
    raise JiraReadError("Atlassian returned an unexpected Jira response envelope.")


async def _search_issues(scope: JiraScope, call: JiraReader, jql: str) -> tuple[JiraIssueRecord, ...]:
    fields = ["summary", "status", "assignee", "updated", "priority", "issuelinks", "components"]
    if scope.estimate_field_id is not None:
        fields.append(scope.estimate_field_id)
    args: dict[str, object] = {"cloudId": scope.site, "jql": jql, "maxResults": 100, "fields": fields, "view": "full"}
    records: dict[str, JiraIssueRecord] = {}
    seen_cursors: set[str] = set()
    for _ in range(40):
        response = await call("searchJiraIssuesUsingJql", args)
        page = JiraIssuePage.model_validate(response.get("issues"))
        for record in page.nodes:
            if not record.key.startswith(f"{scope.project_key}-"):
                raise JiraReadError("Jira returned an issue outside the configured project.")
            if record.key in records:
                raise JiraReadError("Jira returned a duplicate issue. Capture the snapshot again.")
            records[record.key] = record
        if not page.page_info.has_next_page:
            return tuple(records.values())
        cursor = page.page_info.end_cursor
        if not page.nodes or cursor is None or cursor in seen_cursors:
            raise JiraReadError("Jira pagination did not advance. Capture the snapshot again.")
        seen_cursors.add(cursor)
        args["nextPageToken"] = cursor
    raise JiraReadError("Jira search exceeded the 40-page limit for one snapshot.")


def _normalize_issue(record: JiraIssueRecord, scope: JiraScope, in_sprint: bool) -> Issue:
    fields = record.fields
    state = {"new": "todo", "indeterminate": "in_progress", "done": "done"}[fields.category]
    if not in_sprint and state != "done":
        state = "backlog"
    estimate = fields.custom_fields.get(scope.estimate_field_name) if scope.estimate_field_name else None
    if isinstance(estimate, dict):
        if estimate.get("id") != scope.estimate_field_id or "value" not in estimate:
            raise JiraReadError("Jira returned an estimate that does not match the configured field.")
        estimate = estimate["value"]
    priority = {"highest": "urgent", "high": "high", "low": "low", "lowest": "low"}
    return Issue(
        key=record.key,
        summary=fields.summary,
        updated_at=fields.updated,
        points=estimate,
        priority=priority.get(fields.priority.casefold(), "normal"),
        state=state,
        component=fields.components[0].name if len(fields.components) == 1 else None,
        assignee_id=fields.owner,
        blockers=tuple(sorted({
            link.inward_key for link in fields.issuelinks
            if link.name.casefold() == "blocks" and link.inward_key is not None
        })),
    )


async def read_snapshot(scope: JiraScope, call: JiraReader) -> Snapshot:
    if (scope.estimate_field_id is None) != (scope.estimate_field_name is None):
        raise JiraReadError("Set both the Jira estimate field ID and its display name.")
    try:
        sprint = SprintDetails.model_validate(await call("getJiraBoardSprintData", {
            "cloudId": scope.site,
            "boardId": scope.board_id,
            "projectKeyOrId": scope.project_key,
            "includeIssues": False,
        }))
        if sprint.board_project != scope.project_key:
            raise JiraReadError("The Jira board does not belong to the configured project.")

        project = f"project = {scope.project_key}"
        active = await _search_issues(scope, call, f"{project} AND sprint = {sprint.sprint_id} ORDER BY key ASC")
        backlog = await _search_issues(
            scope,
            call,
            f"{project} AND statusCategory != Done AND (sprint is EMPTY OR "
            "(sprint not in openSprints() AND sprint not in futureSprints())) ORDER BY key ASC",
        )
        return Snapshot(
            source="jira",
            project_key=scope.project_key,
            sprint_name=sprint.name,
            captured_at=datetime.now(UTC),
            budget_points=scope.budget_points,
            members=scope.members,
            issues=tuple(_normalize_issue(record, scope, True) for record in active)
            + tuple(_normalize_issue(record, scope, False) for record in backlog),
        )
    except ValidationError:
        raise JiraReadError("Jira returned missing, invalid, or conflicting sprint fields.") from None


async def capture_jira(scope: JiraScope, email: str, api_token: str) -> Snapshot:
    if not email or not api_token:
        raise JiraReadError("Set JIRA_EMAIL and JIRA_API_TOKEN before connecting to Jira.")
    try:
        async with asyncio.timeout(120):
            async with httpx.AsyncClient(auth=httpx.BasicAuth(email, api_token), timeout=15) as http:
                async with streamable_http_client(MCP_URL, http_client=http) as (read, write, _):
                    async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=20)) as session:
                        await session.initialize()

                        async def call(name: str, args: dict[str, object]) -> dict:
                            return _response_data(await session.call_tool(name, args))

                        try:
                            snapshot = await read_snapshot(scope, call)
                        except JiraReadError as error:
                            failure = error
                        else:
                            return snapshot
    except (TimeoutError, httpx.HTTPError, McpError, ExceptionGroup):
        raise JiraReadError("Could not complete the Atlassian MCP read. Check connectivity and Jira access.") from None
    raise failure
