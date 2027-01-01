"""Read-only planning results recorded as versioned reviews."""

from datetime import UTC, datetime
from typing import Annotated, Literal, Self
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field, JsonValue, model_validator

from .planner import Assignment, SprintPlan
from .rebalance import RebalancedPlan
from .scenarios import Scenario, ScenarioComparison
from .snapshot import IssueKey, Label, Points, Snapshot, SnapshotRecord


class ReviewRequest(SnapshotRecord):
    strategy: Literal["greedy", "weighted", "rebalanced"] | None = None
    scenario: Scenario | None = None

    @model_validator(mode="after")
    def validate_selection(self) -> Self:
        if self.scenario is not None and self.strategy is not None:
            raise ValueError("Select a strategy or a scenario")
        return self


class AssigneeDiff(SnapshotRecord):
    issue_key: IssueKey
    before: Label | None
    after: Label
    points: Points


class ReviewRun(SnapshotRecord):
    review_id: UUID
    version: Annotated[int, Field(ge=1)]
    created_at: AwareDatetime
    snapshot: Snapshot
    request: ReviewRequest
    proposal: dict[str, JsonValue]
    diff: tuple[AssigneeDiff, ...] | None
    status: Literal["pending", "approved", "rejected", "simulated", "applying", "applied", "uncertain", "refused"] = "pending"


class ReviewDecision(SnapshotRecord):
    version: Annotated[int, Field(ge=1)]


class ReviewRevision(ReviewDecision):
    request: ReviewRequest


class ReviewEvent(SnapshotRecord):
    version: Annotated[int, Field(ge=1)]
    sequence: Annotated[int, Field(ge=1)]
    action: str
    actor: str
    created_at: AwareDatetime


def build_review(
    snapshot: Snapshot,
    request: ReviewRequest,
    result: SprintPlan | RebalancedPlan | ScenarioComparison,
    proposal: dict[str, JsonValue],
    *,
    review_id: UUID | None = None,
    version: int = 1,
) -> ReviewRun:
    selected = result.scenario if isinstance(result, ScenarioComparison) else result
    return ReviewRun(review_id=review_id or uuid4(), version=version, created_at=datetime.now(UTC),
                     snapshot=snapshot, request=request, proposal=proposal, diff=assignee_diff(selected))


def proposed_assignments(plan: SprintPlan | RebalancedPlan) -> tuple[Assignment, ...] | None:
    if isinstance(plan, SprintPlan):
        return plan.assignments
    if plan.sprint_plan is None:
        return None
    return (*plan.reassignments, *plan.sprint_plan.assignments)


def assignee_diff(plan: SprintPlan | RebalancedPlan) -> tuple[AssigneeDiff, ...] | None:
    assignments = proposed_assignments(plan)
    return None if assignments is None else tuple(
        AssigneeDiff(issue_key=assignment.issue_key, before=assignment.current_assignee_id,
                     after=assignment.proposed_assignee_id, points=assignment.points)
        for assignment in sorted(assignments, key=lambda item: item.issue_key)
        if assignment.current_assignee_id != assignment.proposed_assignee_id
    )
