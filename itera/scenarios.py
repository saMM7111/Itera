"""Compare a snapshot with a read-only staffing, priority, or scope change."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Self

from pydantic import model_validator

from .rebalance import RebalancedPlan, plan_rebalanced
from .snapshot import IssueKey, Label, Points, Snapshot, SnapshotRecord


class Scenario(SnapshotRecord):
    unavailable: tuple[Label, ...] = ()
    urgent: tuple[IssueKey, ...] = ()
    excluded: tuple[IssueKey, ...] = ()
    budget_points: Points | None = None

    @model_validator(mode="after")
    def validate_changes(self) -> Self:
        if not (self.unavailable or self.urgent or self.excluded) and self.budget_points is None:
            raise ValueError("Specify at least one scenario change")
        if set(self.urgent).intersection(self.excluded):
            raise ValueError("An issue cannot be both urgent and excluded")
        return self


@dataclass(frozen=True)
class ProposalChange:
    issue_key: str
    before: str | None
    after: str | None


@dataclass(frozen=True)
class ScenarioComparison:
    assumptions: Scenario
    original_budget_points: Decimal
    baseline: RebalancedPlan
    scenario: RebalancedPlan
    proposal_changes: tuple[ProposalChange, ...] | None


def _proposal_owners(result: RebalancedPlan) -> dict[str, str]:
    assert result.sprint_plan is not None
    return {
        item.issue_key: item.proposed_assignee_id
        for item in (*result.reassignments, *result.sprint_plan.assignments)
    }


def compare_scenario(snapshot: Snapshot, changes: Scenario) -> ScenarioComparison:
    unavailable, urgent, excluded = set(changes.unavailable), set(changes.urgent), set(changes.excluded)
    accounts = {member.account_id for member in snapshot.members}
    if unavailable - accounts:
        raise ValueError("A member marked unavailable is absent from the snapshot")
    if urgent - {issue.key for issue in snapshot.issues if issue.state == "backlog"}:
        raise ValueError("Only backlog issues in the snapshot can be made urgent")
    if excluded - {issue.key for issue in snapshot.issues if issue.state != "done"}:
        raise ValueError("Only unfinished issues in the snapshot can be excluded")

    revised = snapshot.model_copy(update={
        "members": tuple(
            member.model_copy(update={"available": False}) if member.account_id in unavailable else member
            for member in snapshot.members
        ),
        "issues": tuple(
            issue.model_copy(update={"priority": "urgent"}) if issue.key in urgent else issue
            for issue in snapshot.issues if issue.key not in excluded
        ),
        "budget_points": snapshot.budget_points if changes.budget_points is None else changes.budget_points,
    })
    baseline = plan_rebalanced(snapshot)
    scenario = plan_rebalanced(revised)
    proposal_changes = None
    if baseline.sprint_plan is not None and scenario.sprint_plan is not None:
        before = _proposal_owners(baseline)
        after = _proposal_owners(scenario)
        proposal_changes = tuple(
            ProposalChange(key, before.get(key), after.get(key))
            for key in sorted(before.keys() | after.keys()) if before.get(key) != after.get(key)
        )
    return ScenarioComparison(changes, snapshot.budget_points, baseline, scenario, proposal_changes)
