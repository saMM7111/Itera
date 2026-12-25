"""Deterministic sprint selection with baseline and weighted ranking."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from .dependencies import order_dependencies
from .snapshot import Issue, Member, Snapshot


Exclusion = Literal["unavailable", "insufficient_capacity", "missing_required_skills", "wip_limit"]


@dataclass(frozen=True)
class Assignment:
    issue_key: str
    current_assignee_id: str | None
    proposed_assignee_id: str
    points: Decimal


@dataclass(frozen=True)
class CandidateScore:
    account_id: str
    matched_preferred_skills: tuple[str, ...]
    owns_component: bool
    retains_assignee: bool
    remaining_capacity_fraction: Decimal
    score: Decimal


@dataclass(frozen=True)
class RejectedAlternative:
    account_id: str
    reason: Exclusion | Literal["lower_score", "account_id_tie_break"]
    ranking: CandidateScore | None = None


@dataclass(frozen=True)
class RankedAssignment(Assignment):
    ranking: CandidateScore
    alternative: RejectedAlternative | None


@dataclass(frozen=True)
class DeferredIssue:
    issue_key: str
    reason: Literal[
        "blocked", "missing_estimate", "unknown_committed_estimates", "sprint_budget", "no_eligible_member"
    ]
    blockers: tuple[str, ...] = ()


@dataclass(frozen=True)
class SprintPlan:
    assignments: tuple[Assignment, ...]
    deferred: tuple[DeferredIssue, ...]
    known_committed_points: Decimal
    committed_issues_missing_estimates: tuple[str, ...]
    proposed_points: Decimal


@dataclass(frozen=True)
class AssigneeRanking:
    issue_key: str
    candidates: tuple[CandidateScore, ...] = ()
    excluded: tuple[RejectedAlternative, ...] = ()
    reason: Literal["completed_issue", "missing_estimate", "unknown_committed_estimates"] | None = None


def member_exclusion(member: Member, required_skills: set[str], points_after: Decimal, slots_used: int) -> Exclusion | None:
    if not member.available:
        return "unavailable"
    if member.capacity_points == 0 or points_after > member.capacity_points:
        return "insufficient_capacity"
    if not required_skills.issubset(member.skills):
        return "missing_required_skills"
    if slots_used >= member.wip_limit:
        return "wip_limit"
    return None


def score_candidate(issue: Issue, member: Member, points_after: Decimal) -> CandidateScore:
    preferred = set(issue.preferred_skills)
    matches = tuple(sorted(preferred.intersection(member.skills)))
    owns_component = issue.component in member.owned_components
    retains_assignee = issue.assignee_id == member.account_id
    capacity = (member.capacity_points - points_after) / member.capacity_points
    skills_score = Decimal(4 * len(matches)) / len(preferred) if preferred else Decimal(0)
    score = skills_score + 3 * owns_component + 2 * retains_assignee + capacity
    return CandidateScore(member.account_id, matches, owns_component, retains_assignee, capacity, score)


def _rank_eligible(
    issue: Issue,
    points: Decimal,
    eligible: list[Member],
    points_by_member: dict[str | None, Decimal],
) -> list[CandidateScore]:
    return sorted(
        (score_candidate(issue, member, points_by_member[member.account_id] + points) for member in eligible),
        key=lambda candidate: (-candidate.score, candidate.account_id),
    )


def _ranked_assignment(
    issue: Issue,
    points: Decimal,
    eligible: list[Member],
    excluded: dict[str, Exclusion],
    points_by_member: dict[str | None, Decimal],
) -> RankedAssignment:
    rankings = _rank_eligible(issue, points, eligible, points_by_member)
    winner = rankings[0]
    alternative = None
    if len(rankings) > 1:
        runner_up = rankings[1]
        reason = "lower_score" if runner_up.score < winner.score else "account_id_tie_break"
        alternative = RejectedAlternative(runner_up.account_id, reason, runner_up)
    elif excluded:
        account_id = min(excluded)
        alternative = RejectedAlternative(account_id, excluded[account_id])
    return RankedAssignment(issue.key, issue.assignee_id, winner.account_id, points, winner, alternative)


def _workload(committed: list[Issue]) -> tuple[defaultdict[str | None, Decimal], Counter[str | None]]:
    points: defaultdict[str | None, Decimal] = defaultdict(Decimal)
    for issue in committed:
        if issue.points is not None:
            points[issue.assignee_id] += issue.points
    return points, Counter(issue.assignee_id for issue in committed)


def _eligible_members(
    issue: Issue,
    points: Decimal,
    members: tuple[Member, ...],
    points_by_member: defaultdict[str | None, Decimal],
    slots_by_member: Counter[str | None],
) -> tuple[list[Member], dict[str, Exclusion]]:
    required_skills = set(issue.required_skills)
    eligible: list[Member] = []
    excluded: dict[str, Exclusion] = {}
    for member in members:
        account_id = member.account_id
        reason = member_exclusion(
            member, required_skills, points_by_member[account_id] + points, slots_by_member[account_id]
        )
        if reason is None:
            eligible.append(member)
        else:
            excluded[account_id] = reason
    return eligible, excluded


def rank_assignees(snapshot: Snapshot, issue_key: str) -> AssigneeRanking:
    issue = next((item for item in snapshot.issues if item.key == issue_key), None)
    if issue is None:
        raise ValueError("The ticket is absent from the snapshot")
    if issue.state == "done":
        return AssigneeRanking(issue_key, reason="completed_issue")
    if issue.points is None:
        return AssigneeRanking(issue_key, reason="missing_estimate")

    other_commitments = [
        item for item in snapshot.issues if item.key != issue_key and item.state in {"todo", "in_progress"}
    ]
    if any(item.points is None for item in other_commitments):
        return AssigneeRanking(issue_key, reason="unknown_committed_estimates")
    points, slots = _workload(other_commitments)
    eligible, excluded = _eligible_members(issue, issue.points, snapshot.members, points, slots)
    return AssigneeRanking(
        issue_key,
        tuple(_rank_eligible(issue, issue.points, eligible, points)),
        tuple(RejectedAlternative(account_id, reason) for account_id, reason in sorted(excluded.items())),
    )


def plan_greedy(snapshot: Snapshot) -> SprintPlan:
    return _plan(snapshot, weighted=False)


def plan_weighted(snapshot: Snapshot) -> SprintPlan:
    return _plan(snapshot, weighted=True)


def _plan(snapshot: Snapshot, *, weighted: bool) -> SprintPlan:
    issues = {issue.key: issue for issue in snapshot.issues}
    members = {member.account_id: member for member in snapshot.members}
    committed = [issue for issue in snapshot.issues if issue.state in {"todo", "in_progress"}]
    unknown_estimates = tuple(sorted(issue.key for issue in committed if issue.points is None))
    committed_points = sum(
        (issue.points for issue in committed if issue.points is not None), start=Decimal(0)
    )
    points_by_member, slots_by_member = _workload(committed)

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

        eligible, excluded = _eligible_members(issue, issue.points, snapshot.members, points_by_member, slots_by_member)
        if not eligible:
            deferred.append(DeferredIssue(key, "no_eligible_member"))
            continue

        if weighted:
            assignment = _ranked_assignment(issue, issue.points, eligible, excluded, points_by_member)
        else:
            member = min(eligible, key=lambda member: (
                points_by_member[member.account_id], slots_by_member[member.account_id], member.account_id
            ))
            assignment = Assignment(key, issue.assignee_id, member.account_id, issue.points)
        assignments.append(assignment)
        points_by_member[assignment.proposed_assignee_id] += issue.points
        slots_by_member[assignment.proposed_assignee_id] += 1
        proposed_points += issue.points
        satisfied.add(key)

    deferred.extend(
        DeferredIssue(issue.issue_key, "blocked", issue.unresolved_blockers)
        for issue in dependencies.blocked_issues
        if issues[issue.issue_key].state == "backlog"
    )
    return SprintPlan(
        tuple(assignments), tuple(deferred), committed_points, unknown_estimates, proposed_points
    )
