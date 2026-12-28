"""Server-rendered review workspace over the existing fixture planner."""

from asyncio import to_thread
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape

from .analysis import analyze, sprint_readiness
from .fixtures import demo_previous_snapshot
from .rebalance import RebalancedPlan, plan_rebalanced
from .reviews import assignee_diff, proposed_assignments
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


def _select_plan(snapshot: Snapshot, leave: str | None) -> RebalancedPlan:
    if leave is None:
        return plan_rebalanced(snapshot)
    try:
        return compare_scenario(snapshot, Scenario(unavailable=(leave,))).scenario
    except ValueError:
        raise HTTPException(422, "Choose a team member from this sprint") from None


def _workloads(snapshot: Snapshot, result: RebalancedPlan, leave: str | None) -> tuple[Workload, ...]:
    current: defaultdict[str, Decimal] = defaultdict(Decimal)
    proposed: defaultdict[str, Decimal] = defaultdict(Decimal)
    assignments = proposed_assignments(result)
    changes = {item.issue_key: item.proposed_assignee_id for item in assignments or ()}
    for issue in snapshot.issues:
        if issue.points is None or issue.state == "done":
            continue
        committed = issue.state in {"todo", "in_progress"}
        if committed and issue.assignee_id is not None:
            current[issue.assignee_id] += issue.points
        owner = changes.get(issue.key, issue.assignee_id if committed else None)
        if owner is not None:
            proposed[owner] += issue.points
    return tuple(
        Workload(
            name=member.name,
            initials="".join(part[0].upper() for part in member.name.split()[:2]) or "?",
            available=member.available and member.account_id != leave,
            capacity=member.capacity_points,
            current=current[member.account_id],
            proposed=proposed[member.account_id] if assignments is not None else None,
        )
        for member in snapshot.members
    )


def add_dashboard(app: FastAPI, require_reviewer: Callable[..., Snapshot], metrics: Metrics, *, can_save: bool) -> None:
    templates = Environment(loader=FileSystemLoader(WEB / "templates"), autoescape=select_autoescape(("html",)))
    app.mount("/assets", StaticFiles(directory=WEB / "assets"), name="assets")

    @app.get("/", response_class=HTMLResponse)
    def home() -> HTMLResponse:
        return HTMLResponse(templates.get_template("shell.html").render(), headers=PAGE_HEADERS)

    @app.get("/review/workspace", response_class=HTMLResponse)
    async def workspace(
        snapshot: Annotated[Snapshot, Depends(require_reviewer)],
        leave: Annotated[str | None, Query(max_length=200)] = None,
    ) -> HTMLResponse:
        with metrics.operation("plan" if leave is None else "scenario"):
            result = await to_thread(_select_plan, snapshot, leave)
        with metrics.operation("readiness"):
            readiness = sprint_readiness(snapshot)
        previous = demo_previous_snapshot() if snapshot.source == "fixture" else None
        standup = await analyze(snapshot, "standup", previous=previous)
        issues = {issue.key: issue for issue in snapshot.issues}
        names = {member.account_id: member.name for member in snapshot.members}
        selected = proposed_assignments(result)
        committed_points = sum(issue.points for issue in snapshot.issues
                               if issue.state in {"todo", "in_progress"} and issue.points is not None)
        html = templates.get_template("workspace.html").render(
            snapshot=snapshot, issues=issues, names=names, leave=leave, can_save=can_save, plan=result.sprint_plan,
            assignments=selected or (), reassignments={item.issue_key for item in result.reassignments},
            workloads=_workloads(snapshot, result, leave), signals=readiness.decisions, standup=standup,
            committed_points=committed_points, backlog_count=sum(issue.state == "backlog" for issue in snapshot.issues),
            plan_issue=REVIEW_EXCEPTIONS.get(result.reason), affected=result.affected_issue_keys,
        )
        return HTMLResponse(html, headers=PAGE_HEADERS)

    @app.get("/review/export")
    def export(
        snapshot: Annotated[Snapshot, Depends(require_reviewer)],
        leave: Annotated[str | None, Query(max_length=200)] = None,
    ) -> JSONResponse:
        with metrics.operation("plan" if leave is None else "scenario"):
            result = _select_plan(snapshot, leave)
        payload = {
            "dry_run": True, "source": snapshot.source, "snapshot": snapshot,
            "unavailable": [leave] if leave else [], "proposal": result, "diff": assignee_diff(result),
        }
        return JSONResponse(jsonable_encoder(payload, custom_encoder={Decimal: str}),
                            headers={"Cache-Control": "no-store"})
