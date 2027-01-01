"""Server-rendered review workspace over the existing fixture planner."""

from asyncio import to_thread
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader

from .analysis import analyze, sprint_readiness
from .fixtures import demo_previous_snapshot
from .rebalance import plan_rebalanced
from .reviews import AssigneeDiff, ReviewEvent, ReviewRequest, ReviewRun, assignee_diff
from .scenarios import Scenario, compare_scenario
from .snapshot import Snapshot
from .telemetry import Metrics


WEB = Path(__file__).with_name("web")
PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; base-uri 'none'; "
        "frame-ancestors 'none'; form-action 'self'; object-src 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
REVIEW_EXCEPTIONS = {
    "missing_estimates": "Supply estimates for the affected commitments.",
    "blocked_commitments": "Resolve the affected commitments’ prerequisites.",
    "sprint_budget": "Reduce committed scope or raise the sprint budget.",
    "eligible_capacity": "Review team availability, skills, and capacity.",
    "search_limit": "Reduce the scope of this scenario and try again.",
}


@dataclass(frozen=True)
class Workload:
    name: str
    initials: str
    available: bool
    capacity: Decimal
    current: Decimal
    proposed: Decimal | None


@dataclass(frozen=True)
class DashboardView:
    snapshot: Snapshot
    request: ReviewRequest
    proposal: dict[str, Any]
    diff: tuple[AssigneeDiff, ...] | None


def _dashboard_view(
    snapshot: Snapshot, review: ReviewRun | None, leave: str | None, revision: bool, metrics: Metrics,
) -> DashboardView:
    if revision and review is None:
        raise HTTPException(422, "Choose a saved review to revise")
    if review is not None:
        snapshot = review.snapshot
        if not revision:
            return DashboardView(snapshot, review.request, review.proposal, review.diff)
        if review.status not in {"pending", "approved"}:
            raise HTTPException(409, "This review is closed")

    prior = review.request.scenario if review is not None else None
    changes = prior.model_dump() if prior is not None else {}
    changes["unavailable"] = (leave,) if leave else ()
    has_changes = any(changes.get(key) for key in ("unavailable", "urgent", "excluded")) or changes.get("budget_points") is not None
    scenario = Scenario.model_validate(changes) if has_changes else None
    with metrics.operation("scenario" if scenario is not None else "plan"):
        try:
            result = compare_scenario(snapshot, scenario).scenario if scenario is not None else plan_rebalanced(snapshot)
        except ValueError:
            raise HTTPException(422, "Choose a team member from this sprint") from None
    request = ReviewRequest(scenario=scenario) if scenario is not None else ReviewRequest(strategy="rebalanced")
    return DashboardView(snapshot, request, jsonable_encoder(result, custom_encoder={Decimal: str}), assignee_diff(result))


def _workloads(snapshot: Snapshot, assignments: list[dict] | None, scope: Scenario | None) -> tuple[Workload, ...]:
    current: defaultdict[str, Decimal] = defaultdict(Decimal)
    proposed: defaultdict[str, Decimal] = defaultdict(Decimal)
    unavailable = set(scope.unavailable) if scope else set()
    excluded = set(scope.excluded) if scope else set()
    changes = {item["issue_key"]: item["proposed_assignee_id"] for item in assignments or ()}
    for issue in snapshot.issues:
        if issue.points is None or issue.state == "done":
            continue
        committed = issue.state in {"todo", "in_progress"}
        if committed and issue.assignee_id is not None:
            current[issue.assignee_id] += issue.points
        owner = changes.get(issue.key, issue.assignee_id if committed else None)
        if owner is not None and issue.key not in excluded:
            proposed[owner] += issue.points
    return tuple(
        Workload(
            name=member.name,
            initials="".join(part[0].upper() for part in member.name.split()[:2]) or "?",
            available=member.available and member.account_id not in unavailable,
            capacity=member.capacity_points,
            current=current[member.account_id],
            proposed=proposed[member.account_id] if assignments is not None else None,
        )
        for member in snapshot.members
    )


def add_dashboard(
    app: FastAPI, require_reviewer: Callable[..., Snapshot], find_review: Callable[[UUID, int | None], ReviewRun],
    metrics: Metrics, *, can_save: bool, approvals_enabled: bool, fixture_apply_enabled: bool,
    read_audit: Callable[[UUID], tuple[ReviewEvent, ...]] | None, jira_available: bool,
) -> None:
    templates = Environment(loader=FileSystemLoader(WEB / "templates"), autoescape=True)
    app.mount("/assets", StaticFiles(directory=WEB / "assets"), name="assets")

    @app.get("/", response_class=HTMLResponse)
    def home() -> HTMLResponse:
        return HTMLResponse(templates.get_template("shell.jinja").render(), headers=PAGE_HEADERS)

    @app.get("/review/workspace", response_class=HTMLResponse)
    async def workspace(
        snapshot: Annotated[Snapshot, Depends(require_reviewer)],
        leave: Annotated[str | None, Query(max_length=200)] = None,
        review_id: UUID | None = None,
        version: Annotated[int | None, Query(ge=1)] = None,
        revision: bool = False,
    ) -> HTMLResponse:
        review = await to_thread(find_review, review_id, None) if review_id is not None else None
        if revision and review is not None and version is not None and review.version != version:
            raise HTTPException(409, "Review version changed. Open the latest version.")
        view = await to_thread(_dashboard_view, snapshot, review, leave, revision, metrics)
        snapshot = view.snapshot
        proposal = view.proposal.get("scenario", view.proposal)
        plan = proposal.get("sprint_plan", proposal)
        moves = proposal.get("reassignments", [])
        assignments = [*moves, *plan["assignments"]] if plan is not None else None
        scope = view.request.scenario
        with metrics.operation("readiness"):
            readiness = sprint_readiness(snapshot)
        previous = demo_previous_snapshot() if snapshot.source == "fixture" else None
        standup = await analyze(snapshot, "standup", previous=previous)
        events = await to_thread(read_audit, review.review_id) if review is not None and read_audit is not None else ()
        issues = {issue.key: issue for issue in snapshot.issues}
        names = {member.account_id: member.name for member in snapshot.members}
        committed_points = sum(issue.points for issue in snapshot.issues
                               if issue.state in {"todo", "in_progress"} and issue.points is not None)
        budget = scope.budget_points if scope is not None and scope.budget_points is not None else snapshot.budget_points
        html = templates.get_template("workspace.jinja").render(
            snapshot=snapshot, issues=issues, names=names, can_save=can_save, plan=plan, review=review, revision=revision,
            approvals_enabled=approvals_enabled, fixture_apply_enabled=fixture_apply_enabled,
            events=events, jira_available=jira_available,
            leave=scope.unavailable[0] if scope is not None and len(scope.unavailable) == 1 else None,
            unavailable=scope.unavailable if scope is not None else (), active_budget=budget,
            review_request=view.request.model_dump_json(exclude_none=True),
            assignments=assignments or (), reassignments={item["issue_key"] for item in moves},
            workloads=_workloads(snapshot, assignments, scope), signals=readiness.decisions, standup=standup,
            committed_points=committed_points, backlog_count=sum(issue.state == "backlog" for issue in snapshot.issues),
            plan_issue=REVIEW_EXCEPTIONS.get(proposal.get("reason")), affected=proposal.get("affected_issue_keys", ()),
        )
        return HTMLResponse(html, headers=PAGE_HEADERS)

    @app.get("/review/export")
    def export(
        snapshot: Annotated[Snapshot, Depends(require_reviewer)],
        leave: Annotated[str | None, Query(max_length=200)] = None,
        review_id: UUID | None = None,
        version: Annotated[int | None, Query(ge=1)] = None,
        revision: bool = False,
    ) -> JSONResponse:
        review = find_review(review_id, version) if review_id is not None else None
        view = _dashboard_view(snapshot, review, leave, revision, metrics)
        if review is not None and not revision:
            payload = {"dry_run": True, "source": review.snapshot.source, **review.model_dump(mode="json")}
        else:
            scope = view.request.scenario
            payload = {
                "dry_run": True, "source": view.snapshot.source, "snapshot": view.snapshot,
                "unavailable": scope.unavailable if scope else (), "request": view.request,
                "proposal": view.proposal, "diff": view.diff,
            }
        return JSONResponse(jsonable_encoder(payload, custom_encoder={Decimal: str}),
                            headers={"Cache-Control": "no-store"})
