"""Read-only triage, risk and standup analysis with optional model annotations."""

import asyncio
import re
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Annotated, Literal

import httpx
from pydantic import Field, ValidationError

from .dependencies import PRIORITY_ORDER, order_dependencies
from .snapshot import IssueKey, Label, Priority, Snapshot, SnapshotRecord


AnalysisMode = Literal["triage", "risk", "standup"]
MODEL_FACT_LIMIT = 12
MODEL_COMPONENT_LIMIT = 40
MODEL_TIMEOUT_SECONDS = 120
ISSUE_REFERENCE = re.compile(r"(?<![\w-])[A-Z][A-Z0-9_]*-[1-9][0-9]*(?![\w-])", re.IGNORECASE)


class Evidence(SnapshotRecord):
    kind: Literal[
        "missing_estimate", "missing_component", "blocker", "cycle", "workload", "change", "newly_visible",
        "unassigned_commitment", "budget",
    ]
    issue_keys: Annotated[tuple[IssueKey, ...], Field(min_length=1)]
    detail: str
    summary: Label | None = None


class Annotation(SnapshotRecord):
    issue_keys: Annotated[tuple[IssueKey, ...], Field(min_length=1, max_length=8)]
    note: Annotated[str, Field(min_length=1, max_length=400)]
    inferred_component: Label | None = None


class ModelAnnotations(SnapshotRecord):
    annotations: Annotated[tuple[Annotation, ...], Field(max_length=6)]


class AnalysisInput(SnapshotRecord):
    mode: AnalysisMode
    evidence: tuple[Evidence, ...]
    component_choices: tuple[Label, ...] = ()


class BacklogItem(SnapshotRecord):
    issue_key: IssueKey
    priority: Priority
    ready: bool
    open_blockers: tuple[IssueKey, ...]
    missing_estimate: bool
    missing_component: bool


class AnalysisReport(SnapshotRecord):
    mode: AnalysisMode
    source: Literal["fixture", "jira"]
    status: Literal["deterministic", "model", "missing_history", "model_unavailable", "invalid_model_output"]
    evidence: tuple[Evidence, ...] = ()
    annotations: tuple[Annotation, ...] = ()
    backlog: tuple[BacklogItem, ...] | None = None


class ReadinessReport(SnapshotRecord):
    source: Literal["fixture", "jira"]
    status: Literal["ready", "needs_review"]
    decisions: tuple[Evidence, ...]


ModelCall = Callable[[AnalysisInput], Awaitable[str]]


def _open_blockers(snapshot: Snapshot, *, backlog_only: bool = False) -> tuple[Evidence, ...]:
    states = {issue.key: issue.state for issue in snapshot.issues}
    results: list[Evidence] = []
    for issue in sorted(snapshot.issues, key=lambda item: (PRIORITY_ORDER[item.priority], item.key)):
        if issue.state == "done" or (backlog_only and issue.state != "backlog"):
            continue
        for blocker in sorted(set(issue.blockers)):
            state = states.get(blocker)
            if state != "done":
                detail = f"{blocker} is open." if state else f"{blocker} is absent from the snapshot."
                results.append(Evidence(kind="blocker", issue_keys=(issue.key, blocker), detail=detail))
    return tuple(results)


def _triage(snapshot: Snapshot) -> tuple[tuple[Evidence, ...], tuple[BacklogItem, ...]]:
    results = list(_open_blockers(snapshot, backlog_only=True))
    blockers: dict[str, list[str]] = {}
    for result in results:
        issue_key, blocker = result.issue_keys
        blockers.setdefault(issue_key, []).append(blocker)
    issues = {issue.key: issue for issue in snapshot.issues if issue.state == "backlog"}
    rows = [
        BacklogItem(
            issue_key=issue.key, priority=issue.priority, ready=issue.key not in blockers and issue.points is not None,
            open_blockers=tuple(blockers.get(issue.key, ())), missing_estimate=issue.points is None,
            missing_component=issue.component is None,
        )
        for issue in issues.values()
    ]
    rows.sort(key=lambda item: (PRIORITY_ORDER[item.priority], not item.ready, item.issue_key))
    for row in rows:
        issue = issues[row.issue_key]
        if row.missing_estimate:
            results.append(Evidence(kind="missing_estimate", issue_keys=(issue.key,), detail="Estimate is missing."))
        if row.missing_component:
            results.append(Evidence(kind="missing_component", issue_keys=(issue.key,),
                                    detail="No single planning component is set.", summary=issue.summary))
    return tuple(results), tuple(rows)


def _risks(snapshot: Snapshot) -> tuple[Evidence, ...]:
    results = list(_open_blockers(snapshot))
    cycle = order_dependencies(snapshot).cycle_path
    if cycle:
        results.append(Evidence(kind="cycle", issue_keys=cycle[:-1], detail=" -> ".join(cycle)))

    for member in sorted(snapshot.members, key=lambda item: item.account_id):
        assigned = sorted(
            (issue for issue in snapshot.issues if issue.assignee_id == member.account_id
             and issue.state in {"todo", "in_progress"}), key=lambda item: item.key,
        )
        if not assigned:
            continue
        known_points = sum(issue.points for issue in assigned if issue.points is not None)
        reasons = []
        if not member.available:
            reasons.append("assignee is unavailable")
        if known_points > member.capacity_points:
            reasons.append(f"{known_points} known points exceed {member.capacity_points} available points")
        if len(assigned) > member.wip_limit:
            reasons.append(f"{len(assigned)} commitments exceed the WIP limit of {member.wip_limit}")
        if reasons:
            results.append(Evidence(kind="workload", issue_keys=tuple(issue.key for issue in assigned),
                                    detail=", ".join(reasons).capitalize() + "."))
    return tuple(results)


def _standup(snapshot: Snapshot, previous: Snapshot) -> tuple[Evidence, ...]:
    before = {issue.key: issue for issue in previous.issues}
    results: list[Evidence] = []
    for issue in sorted(snapshot.issues, key=lambda item: item.key):
        old = before.get(issue.key)
        if old is None:
            results.append(Evidence(kind="newly_visible", issue_keys=(issue.key,),
                                    detail="Ticket appears in the current snapshot for the first time in this comparison."))
            continue
        changes = []
        if old.state != issue.state:
            changes.append(f"state changed from {old.state} to {issue.state}")
        if old.assignee_id != issue.assignee_id:
            changes.append("assignee changed")
        if old.points != issue.points:
            changes.append("estimate changed")
        if changes:
            results.append(Evidence(kind="change", issue_keys=(issue.key,), detail=", ".join(changes).capitalize() + "."))
    return tuple(results)


def sprint_readiness(snapshot: Snapshot) -> ReadinessReport:
    decisions = list(_risks(snapshot))
    accounts = {member.account_id for member in snapshot.members}
    open_issues = sorted((issue for issue in snapshot.issues if issue.state != "done"), key=lambda item: item.key)
    committed_keys = []
    known_points = Decimal(0)
    for issue in open_issues:
        if issue.points is None:
            decisions.append(Evidence(kind="missing_estimate", issue_keys=(issue.key,), detail="Supply an estimate."))
        if issue.state in {"todo", "in_progress"}:
            committed_keys.append(issue.key)
            if issue.points is not None:
                known_points += issue.points
            if issue.assignee_id not in accounts:
                decisions.append(Evidence(kind="unassigned_commitment", issue_keys=(issue.key,),
                                          detail="Assign this commitment to a configured team member."))
    if known_points > snapshot.budget_points:
        decisions.append(Evidence(kind="budget", issue_keys=tuple(committed_keys), detail=(
            f"Review sprint scope or budget. {known_points} known points exceed the {snapshot.budget_points} point budget."
        )))
    return ReadinessReport(source=snapshot.source, status="needs_review" if decisions else "ready",
                           decisions=tuple(decisions))


async def analyze(
    snapshot: Snapshot, mode: AnalysisMode, *, previous: Snapshot | None = None, model: ModelCall | None = None,
) -> AnalysisReport:
    backlog = None
    if mode == "triage":
        evidence, backlog = _triage(snapshot)
    elif mode == "risk":
        evidence = _risks(snapshot)
    else:
        if (previous is None or previous.captured_at >= snapshot.captured_at
                or previous.source != snapshot.source or previous.project_key != snapshot.project_key
                or previous.sprint_name != snapshot.sprint_name):
            return AnalysisReport(mode=mode, source=snapshot.source, status="missing_history")
        evidence = _standup(snapshot, previous)

    report = AnalysisReport(mode=mode, source=snapshot.source, status="deterministic", evidence=evidence, backlog=backlog)
    if model is None or not evidence:
        return report

    model_evidence = tuple(item for item in evidence if len(item.issue_keys) <= 8 and len(item.detail) <= 512)
    model_evidence = model_evidence[:MODEL_FACT_LIMIT]
    if not model_evidence:
        return report
    components: set[str] = set()
    if mode == "triage" and any(item.kind == "missing_component" for item in model_evidence):
        components.update(issue.component for issue in snapshot.issues if issue.component is not None)
        components.update(component for member in snapshot.members for component in member.owned_components)
    model_input = AnalysisInput(mode=mode, evidence=model_evidence,
                                component_choices=tuple(sorted(components)[:MODEL_COMPONENT_LIMIT]))
    try:
        async with asyncio.timeout(MODEL_TIMEOUT_SECONDS):
            response = await model(model_input)
    except (TimeoutError, OSError, httpx.HTTPError):
        return report.model_copy(update={"status": "model_unavailable"})

    try:
        output = ModelAnnotations.model_validate_json(response)
    except ValidationError:
        return report.model_copy(update={"status": "invalid_model_output"})
    known_keys = {key for item in model_evidence for key in item.issue_keys}
    missing_components = {item.issue_keys[0] for item in model_evidence if item.kind == "missing_component"}
    for annotation in output.annotations:
        cited_keys = set(annotation.issue_keys)
        mentioned_keys = {key.upper() for key in ISSUE_REFERENCE.findall(annotation.note)}
        if not cited_keys <= known_keys or not mentioned_keys <= cited_keys:
            return report.model_copy(update={"status": "invalid_model_output"})
        if annotation.inferred_component is not None and (
            annotation.inferred_component not in model_input.component_choices
            or len(cited_keys) != 1 or not cited_keys <= missing_components
        ):
            return report.model_copy(update={"status": "invalid_model_output"})
    return report.model_copy(update={"status": "model", "annotations": output.annotations})
