"""Shared input contract for fixture and Jira sprint snapshots."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


IssueKey = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]*-[1-9][0-9]*$")]
Label = Annotated[str, Field(min_length=1, max_length=200)]
Points = Annotated[Decimal, Field(ge=0, max_digits=7, decimal_places=2)]
Priority = Literal["urgent", "high", "normal", "low"]


class SnapshotRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Member(SnapshotRecord):
    account_id: Label
    name: Label
    skills: tuple[Label, ...] = ()
    owned_components: tuple[Label, ...] = ()
    capacity_points: Points
    wip_limit: Annotated[int, Field(ge=0)]
    available: bool = True


class Issue(SnapshotRecord):
    key: IssueKey
    summary: Label
    updated_at: AwareDatetime
    points: Points | None
    priority: Priority = "normal"
    state: Literal["backlog", "todo", "in_progress", "done"] = "backlog"
    component: Label | None = None
    required_skills: tuple[Label, ...] = ()
    preferred_skills: tuple[Label, ...] = ()
    blockers: tuple[IssueKey, ...] = ()
    assignee_id: Label | None = None


class Snapshot(SnapshotRecord):
    source: Literal["fixture", "jira"]
    project_key: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]*$")]
    sprint_name: Label
    captured_at: AwareDatetime
    budget_points: Points
    members: tuple[Member, ...]
    issues: tuple[Issue, ...]

    @model_validator(mode="after")
    def validate_unique_records(self) -> Self:
        if len({member.account_id for member in self.members}) != len(self.members):
            raise ValueError("Team account IDs must be unique")
        if len({issue.key for issue in self.issues}) != len(self.issues):
            raise ValueError("Issue keys must be unique")
        return self
