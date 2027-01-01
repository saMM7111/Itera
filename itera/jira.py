"""Capture a project-scoped sprint and backlog through Atlassian MCP."""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult, TextContent
from pydantic import AliasPath, AwareDatetime, BaseModel, Field, ValidationError

from .approvals import ApprovalGrant, AuthorizationRejected, check_expiry
from .reviews import AssigneeDiff, ReviewRun
from .snapshot import Issue, IssueKey, JiraOrigin, JiraSite, Label, Member, Points, ProjectKey, Snapshot, SnapshotRecord


MCP_URL = "https://mcp.atlassian.com/v2/mcp?tools=all"
JIRA_REQUEST_TIMEOUT_SECONDS = 120
JiraReader = Callable[[str, dict[str, object]], Awaitable[dict]]


class JiraReadError(Exception):
    """A Jira read failed or returned data that Itera cannot safely interpret."""


class JiraIssueChanged(JiraReadError):
    """A Jira issue no longer matches the captured state."""


class JiraWriteUncertain(JiraReadError):
    """Jira may have received an assignment whose outcome is unverified."""


class JiraScope(SnapshotRecord):
    site: JiraSite
    project_key: ProjectKey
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


class JiraAccount(BaseModel):
    account_id: Label = Field(alias="accountId")


class JiraAssignmentState(BaseModel):
    key: IssueKey
    project: Label = Field(validation_alias=AliasPath("fields", "project", "key"))
    assignee: JiraAccount | None = Field(validation_alias=AliasPath("fields", "assignee"))
    updated: AwareDatetime = Field(validation_alias=AliasPath("fields", "updated"))
    status: Literal["new", "indeterminate", "done"] = Field(
        validation_alias=AliasPath("fields", "status", "statusCategory", "key")
    )

    @classmethod
    def read(cls, response: dict) -> "JiraAssignmentState":
        if "issues" in response:
            issues = response["issues"]
            nodes = issues.get("nodes") if isinstance(issues, dict) else None
            if not isinstance(nodes, list) or len(nodes) != 1:
                raise JiraReadError("Jira did not return exactly one issue for the freshness check.")
            response = nodes[0]
        state = cls.model_validate(response)
        timestamp = response["fields"]["updated"]
        if not isinstance(timestamp, str) or re.search(r"T\d{2}:\d{2}:\d{2}", timestamp) is None:
            raise JiraReadError("Jira returned an update time rounded to the minute. Capture the issue again.")
        return state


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
        sprint = await _active_sprint(scope, call)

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
            jira_origin=JiraOrigin(site=scope.site, board_id=scope.board_id, sprint_id=sprint.sprint_id),
            sprint_name=sprint.name,
            captured_at=datetime.now(UTC),
            budget_points=scope.budget_points,
            members=scope.members,
            issues=tuple(_normalize_issue(record, scope, True) for record in active)
            + tuple(_normalize_issue(record, scope, False) for record in backlog),
        )
    except ValidationError:
        raise JiraReadError("Jira returned missing, invalid, or conflicting sprint fields.") from None


async def _active_sprint(scope: JiraScope, call: JiraReader) -> SprintDetails:
    sprint = SprintDetails.model_validate(await call("getJiraBoardSprintData", {
        "cloudId": scope.site, "boardId": scope.board_id, "projectKeyOrId": scope.project_key, "includeIssues": False,
    }))
    if sprint.board_project != scope.project_key:
        raise JiraReadError("The Jira board does not belong to the configured project.")
    return sprint


async def verify_issue_freshness(scope: JiraScope, snapshot: Snapshot, issue_key: str, call: JiraReader) -> Issue:
    if snapshot.source != "jira" or snapshot.project_key != scope.project_key:
        raise JiraReadError("The captured Jira snapshot must match the configured project.")
    captured = next((issue for issue in snapshot.issues if issue.key == issue_key), None)
    if captured is None or not issue_key.startswith(f"{scope.project_key}-"):
        raise JiraReadError("Select an issue from the captured Jira project.")
    if captured.state == "done":
        raise JiraIssueChanged("The captured issue was already complete.")

    current = await _read_issue_assignment(scope, captured.key, call)
    owner = current.assignee.account_id if current.assignee is not None else None
    expected_status = {"todo": "new", "in_progress": "indeterminate"}.get(captured.state)
    if (current.status == "done" or owner != captured.assignee_id or current.updated != captured.updated_at
            or (expected_status is not None and current.status != expected_status)):
        raise JiraIssueChanged("The issue changed after capture. Capture the sprint again before review.")
    return captured


async def _read_issue_assignment(scope: JiraScope, issue_key: str, call: JiraReader) -> JiraAssignmentState:
    response = await call("getJiraIssue", {
        "cloudId": scope.site,
        "issueIdOrKey": issue_key,
        "view": "full",
        "fields": ["project", "assignee", "updated", "status"],
    })
    try:
        current = JiraAssignmentState.read(response)
    except ValidationError:
        raise JiraReadError("Jira returned incomplete issue state for the freshness check.") from None
    if current.key != issue_key or current.project != scope.project_key:
        raise JiraReadError("Jira returned an issue outside the requested project or scope.")
    return current


async def _read_jira[T](email: str, api_token: str, read_jira: Callable[[JiraReader], Awaitable[T]]) -> T:
    if not email or not api_token:
        raise JiraReadError("Set JIRA_EMAIL and JIRA_API_TOKEN before connecting to Jira.")
    try:
        async with asyncio.timeout(JIRA_REQUEST_TIMEOUT_SECONDS):
            async with httpx.AsyncClient(auth=httpx.BasicAuth(email, api_token), timeout=15) as http:
                async with streamable_http_client(MCP_URL, http_client=http) as (read, write, _):
                    async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=20)) as session:
                        await session.initialize()

                        async def call(name: str, args: dict[str, object]) -> dict:
                            return _response_data(await session.call_tool(name, args))

                        try:
                            data = await read_jira(call)
                        except (JiraReadError, AuthorizationRejected) as error:
                            failure = error
                        else:
                            return data
    except (TimeoutError, httpx.HTTPError, McpError, ExceptionGroup):
        raise JiraReadError("Could not complete the Atlassian MCP read. Check connectivity and Jira access.") from None
    raise failure


async def capture_jira(scope: JiraScope, email: str, api_token: str) -> Snapshot:
    return await _read_jira(email, api_token, lambda call: read_snapshot(scope, call))


async def check_jira_issue(
    scope: JiraScope, snapshot: Snapshot, issue_key: str, email: str, api_token: str,
) -> Issue:
    return await _read_jira(email, api_token, lambda call: verify_issue_freshness(scope, snapshot, issue_key, call))


def approved_jira_change(scope: JiraScope, allowed_issue: str | None, run: ReviewRun) -> AssigneeDiff:
    origin = run.snapshot.jira_origin
    if (allowed_issue is None or run.snapshot.source != "jira" or origin is None
            or (origin.site, origin.board_id, run.snapshot.project_key) != (scope.site, scope.board_id, scope.project_key)
            or not run.diff or len(run.diff) != 1 or run.diff[0].issue_key != allowed_issue):
        raise AuthorizationRejected("Jira approval requires one assignment on the configured test issue")
    change = run.diff[0]
    original = next((issue for issue in run.snapshot.issues if issue.key == allowed_issue), None)
    if (original is None or original.assignee_id != change.before or original.points != change.points
            or change.after == change.before or original.state == "done"
            or not any(member.account_id == change.after and member.available for member in run.snapshot.members)):
        raise AuthorizationRejected("The Jira assignment does not match the captured issue and team")
    return change


async def check_jira_assignment(
    scope: JiraScope, run: ReviewRun, change: AssigneeDiff, grant: ApprovalGrant, email: str, api_token: str,
    *, dry_run: bool,
) -> None:
    write_started = False

    async def check_and_edit(call: JiraReader) -> None:
        nonlocal write_started
        try:
            sprint = await _active_sprint(scope, call)
        except ValidationError:
            raise JiraIssueChanged("Jira could not confirm the reviewed active sprint") from None
        origin = run.snapshot.jira_origin
        if origin is None or sprint.sprint_id != origin.sprint_id or sprint.name != run.snapshot.sprint_name:
            raise JiraIssueChanged("The active Jira sprint changed. Capture it again before review.")
        await verify_issue_freshness(scope, run.snapshot, change.issue_key, call)
        check_expiry(grant)
        if dry_run:
            return
        write_started = True
        await call("editJiraIssue", {
            "cloudId": scope.site, "issueIdOrKey": change.issue_key, "assignee": {"id": change.after},
        })
        result = await _read_issue_assignment(scope, change.issue_key, call)
        if result.assignee is None or result.assignee.account_id != change.after:
            raise JiraWriteUncertain("Jira returned an unexpected assignee after the edit")

    try:
        await _read_jira(email, api_token, check_and_edit)
    except JiraReadError:
        if write_started:
            raise JiraWriteUncertain("The Jira assignment outcome is unverified. Check Jira before taking further action.") from None
        raise


async def observe_jira_assignment(scope: JiraScope, run: ReviewRun, email: str, api_token: str) -> bool:
    # This read remains available when the runtime writes flag is unset.
    target = run.diff[0].issue_key if run.diff else None
    change = approved_jira_change(scope, target, run)
    captured = next(issue for issue in run.snapshot.issues if issue.key == change.issue_key)

    async def read_back(call: JiraReader) -> bool:
        current = await _read_issue_assignment(scope, change.issue_key, call)
        return (current.assignee is not None and current.assignee.account_id == change.after
                and current.updated > captured.updated_at)

    return await _read_jira(email, api_token, read_back)
