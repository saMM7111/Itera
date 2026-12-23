"""Find the fewest owner changes that make committed sprint work feasible."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from .dependencies import order_dependencies
from .planner import Assignment, Exclusion, SprintPlan, member_exclusion, plan_weighted, score_candidate
from .snapshot import Issue, Member, Snapshot


MAX_SEARCH_STATES = 50_000
MAX_SEARCH_ISSUES = 100


@dataclass(frozen=True)
class Reassignment(Assignment):
    reason: Exclusion | Literal["no_current_team_assignee", "makes_room"]


@dataclass(frozen=True)
class RebalancedPlan:
    status: Literal["balanced", "rebalanced", "infeasible", "search_limit"]
    reason: Literal[
        "missing_estimates", "blocked_commitments", "sprint_budget", "eligible_capacity", "search_limit"
    ] | None = None
    affected_issue_keys: tuple[str, ...] = ()
    reassignments: tuple[Reassignment, ...] = ()
    sprint_plan: SprintPlan | None = None


@dataclass(frozen=True)
class CommittedWork:
    issue: Issue
    points: Decimal
    candidates: tuple[Member, ...]


class SearchLimitReached(Exception):
    pass


def _minimum_changes(work: list[CommittedWork]) -> dict[str, str] | None:
    points: defaultdict[str, Decimal] = defaultdict(Decimal)
    slots: Counter[str] = Counter()
    chosen: dict[str, str] = {}
    best: dict[str, str] | None = None
    best_count = len(work) + 1
    visited = 0

    def search(index: int, changed: int) -> None:
        nonlocal best, best_count, visited
        if changed >= best_count:
            return
        if visited >= MAX_SEARCH_STATES:
            raise SearchLimitReached
        visited += 1
        if index == len(work):
            best, best_count = chosen.copy(), changed
            return

        item = work[index]
        issue = item.issue
        required = set(issue.required_skills)
        eligible = [
            member
            for member in item.candidates
            if member_exclusion(
                member, required, points[member.account_id] + item.points, slots[member.account_id]
            ) is None
        ]
        eligible.sort(key=lambda member: (
            member.account_id != issue.assignee_id,
            -score_candidate(issue, member, points[member.account_id] + item.points).score,
            member.account_id,
        ))
        for member in eligible:
            account_id = member.account_id
            chosen[issue.key] = account_id
            points[account_id] += item.points
            slots[account_id] += 1
            search(index + 1, changed + (account_id != issue.assignee_id))
            slots[account_id] -= 1
            points[account_id] -= item.points
            del chosen[issue.key]

    search(0, 0)
    return best


def plan_rebalanced(snapshot: Snapshot) -> RebalancedPlan:
    committed = sorted(
        (issue for issue in snapshot.issues if issue.state in {"todo", "in_progress"}), key=lambda issue: issue.key
    )
    missing = tuple(issue.key for issue in committed if issue.points is None)
    if missing:
        return RebalancedPlan("infeasible", "missing_estimates", missing)

    committed_keys = {issue.key for issue in committed}
    done = {issue.key for issue in snapshot.issues if issue.state == "done"}
    ordered = set(order_dependencies(snapshot).ordered_keys)
    blocked = tuple(
        issue.key for issue in committed
        if issue.key not in ordered or set(issue.blockers) - committed_keys - done
    )
    if blocked:
        return RebalancedPlan("infeasible", "blocked_commitments", blocked)

    initial_points: defaultdict[str | None, Decimal] = defaultdict(Decimal)
    initial_slots = Counter(issue.assignee_id for issue in committed)
    work: list[CommittedWork] = []
    for issue in committed:
        assert issue.points is not None
        initial_points[issue.assignee_id] += issue.points
        required = set(issue.required_skills)
        candidates = tuple(
            member for member in snapshot.members if member_exclusion(member, required, issue.points, 0) is None
        )
        work.append(CommittedWork(issue, issue.points, candidates))
    if sum(initial_points.values()) > snapshot.budget_points:
        return RebalancedPlan("infeasible", "sprint_budget", tuple(issue.key for issue in committed))
    without_candidates = tuple(item.issue.key for item in work if not item.candidates)
    if without_candidates:
        return RebalancedPlan("infeasible", "eligible_capacity", without_candidates)

    members = {member.account_id: member for member in snapshot.members}
    problems: dict[str, Exclusion | Literal["no_current_team_assignee"]] = {}
    for issue in committed:
        owner = members.get(issue.assignee_id) if issue.assignee_id is not None else None
        if owner is None:
            problems[issue.key] = "no_current_team_assignee"
            continue
        reason = member_exclusion(
            owner, set(issue.required_skills), initial_points[owner.account_id], initial_slots[owner.account_id] - 1
        )
        if reason is not None:
            problems[issue.key] = reason
    if not problems:
        return RebalancedPlan("balanced", sprint_plan=plan_weighted(snapshot))
    if len(work) > MAX_SEARCH_ISSUES:
        return RebalancedPlan("search_limit", "search_limit", tuple(problems))

    work.sort(key=lambda item: (len(item.candidates), -item.points, item.issue.key))
    try:
        owners = _minimum_changes(work)
    except SearchLimitReached:
        return RebalancedPlan("search_limit", "search_limit", tuple(problems))
    if owners is None:
        return RebalancedPlan("infeasible", "eligible_capacity", tuple(problems))

    changes = tuple(
        Reassignment(
            item.issue.key, item.issue.assignee_id, owners[item.issue.key], item.points,
            problems.get(item.issue.key, "makes_room"),
        )
        for item in sorted(work, key=lambda item: item.issue.key)
        if owners[item.issue.key] != item.issue.assignee_id
    )
    after = {change.issue_key: change.proposed_assignee_id for change in changes}
    revised_issues = tuple(
        issue.model_copy(update={"assignee_id": after[issue.key]}) if issue.key in after else issue
        for issue in snapshot.issues
    )
    revised = snapshot.model_copy(update={"issues": revised_issues})
    return RebalancedPlan("rebalanced", reassignments=changes, sprint_plan=plan_weighted(revised))
