"""Deterministic baseline for proposing new sprint work."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from .dependencies import order_dependencies
from .snapshot import Snapshot


@dataclass(frozen=True)
class Assignment:
    issue_key: str
    current_assignee_id: str | None
    proposed_assignee_id: str
    points: Decimal


@dataclass(frozen=True)
class DeferredIssue:
    issue_key: str
    reason: Literal[
        "blocked", "missing_estimate", "unknown_committed_estimates", "sprint_budget", "no_eligible_member"
    ]
    blockers: tuple[str, ...] = ()


@dataclass(frozen=True)
class GreedyPlan:
    assignments: tuple[Assignment, ...]
    deferred: tuple[DeferredIssue, ...]
    known_committed_points: Decimal
    committed_issues_missing_estimates: tuple[str, ...]
    proposed_points: Decimal


def plan_greedy(snapshot: Snapshot) -> GreedyPlan:
    issues = {issue.key: issue for issue in snapshot.issues}
    members = {member.account_id: member for member in snapshot.members}
    committed = [issue for issue in snapshot.issues if issue.state in {"todo", "in_progress"}]
    unknown_estimates = tuple(sorted(issue.key for issue in committed if issue.points is None))
    committed_points = sum(
        (issue.points for issue in committed if issue.points is not None), start=Decimal(0)
    )
    points_by_member: defaultdict[str | None, Decimal] = defaultdict(Decimal)
    slots_by_member = Counter(issue.assignee_id for issue in committed)
    for issue in committed:
        if issue.points is not None:
            points_by_member[issue.assignee_id] += issue.points

    dependencies = order_dependencies(snapshot)
    satisfied = {issue.key for issue in snapshot.issues if issue.state == "done"}
    assignments: list[Assignment] = []
    deferred: list[DeferredIssue] = []
    proposed_points = Decimal(0)
    for key in dependencies.ordered_keys:
        issue = issues[key]
        blockers = tuple(sorted(set(issue.blockers) - satisfied))
        if issue.state != "backlog":
            owner = members.get(issue.assignee_id) if issue.assignee_id is not None else None
            if not blockers and issue.points is not None and owner is not None and owner.available:
                satisfied.add(key)
            continue
        if blockers:
            deferred.append(DeferredIssue(key, "blocked", blockers))
            continue
        if issue.points is None:
            deferred.append(DeferredIssue(key, "missing_estimate"))
            continue
        if unknown_estimates:
            deferred.append(DeferredIssue(key, "unknown_committed_estimates"))
            continue
        if committed_points + proposed_points + issue.points > snapshot.budget_points:
            deferred.append(DeferredIssue(key, "sprint_budget"))
            continue

        required_skills = set(issue.required_skills)
        eligible = (
            member
            for member in snapshot.members
            if member.available
            and member.capacity_points > 0
            and required_skills.issubset(member.skills)
            and points_by_member[member.account_id] + issue.points <= member.capacity_points
            and slots_by_member[member.account_id] < member.wip_limit
        )
        member = min(
            eligible,
            key=lambda member: (
                points_by_member[member.account_id], slots_by_member[member.account_id], member.account_id
            ),
            default=None,
        )
        if member is None:
            deferred.append(DeferredIssue(key, "no_eligible_member"))
            continue

        assignments.append(Assignment(key, issue.assignee_id, member.account_id, issue.points))
        points_by_member[member.account_id] += issue.points
        slots_by_member[member.account_id] += 1
        proposed_points += issue.points
        satisfied.add(key)

    deferred.extend(
        DeferredIssue(issue.issue_key, "blocked", issue.unresolved_blockers)
        for issue in dependencies.blocked_issues
        if issues[issue.issue_key].state == "backlog"
    )
    return GreedyPlan(
        tuple(assignments), tuple(deferred), committed_points, unknown_estimates, proposed_points
    )
