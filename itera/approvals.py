"""Signed reviewer authorization and read-only validation of fixture changes."""

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID, uuid4

from itsdangerous import BadData, URLSafeTimedSerializer
from pydantic import AwareDatetime, Field, SecretStr, ValidationError

from .reviews import AssigneeDiff, ReviewDecision, ReviewRun
from .snapshot import IssueKey, Label, Snapshot, SnapshotRecord


REVIEWER = "local_reviewer"
APPROVAL_TTL_SECONDS = 300


class AuthorizationRejected(ValueError):
    pass


class FixtureOutOfDate(ValueError):
    pass


class ApprovalGrant(SnapshotRecord):
    authorization_id: UUID
    review_id: UUID
    version: Annotated[int, Field(ge=1)]
    project: Label
    reviewer: Literal["local_reviewer"] = REVIEWER
    scope_digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    expires_at: AwareDatetime


class ApplyRequest(ReviewDecision):
    authorization: Annotated[SecretStr, Field(min_length=1, max_length=4096)]
    dry_run: Annotated[bool, Field(strict=True)] = True


def _now() -> datetime:
    return datetime.now(UTC)


def _scope_digest(run: ReviewRun) -> str:
    snapshot = run.snapshot.model_dump(mode="json")
    diff = [item.model_dump(mode="json") for item in run.diff or ()]
    return sha256(json.dumps({"snapshot": snapshot, "diff": diff}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def create_grant(run: ReviewRun) -> ApprovalGrant:
    return ApprovalGrant(
        authorization_id=uuid4(), review_id=run.review_id, version=run.version, project=run.snapshot.project_key,
        scope_digest=_scope_digest(run), expires_at=_now() + timedelta(seconds=APPROVAL_TTL_SECONDS),
    )


def check_expiry(grant: ApprovalGrant) -> None:
    if _now() >= grant.expires_at:
        raise AuthorizationRejected("Approval expired. Save a new review version.")


def check_binding(grant: ApprovalGrant, run: ReviewRun) -> None:
    check_expiry(grant)
    if (grant.review_id != run.review_id or grant.version != run.version or grant.project != run.snapshot.project_key
            or grant.scope_digest != _scope_digest(run)):
        raise AuthorizationRejected("Approval does not match this review version and assignment diff")


class ApprovalAuthority:
    def __init__(self, secret: SecretStr) -> None:
        self.serializer = URLSafeTimedSerializer(
            secret.get_secret_value(), salt="itera-review-authorization-v1", signer_kwargs={"digest_method": sha256},
        )

    def issue(self, grant: ApprovalGrant) -> str:
        check_expiry(grant)
        return self.serializer.dumps(grant.model_dump(mode="json"))

    def read(self, authorization: SecretStr) -> ApprovalGrant:
        try:
            claims = self.serializer.loads(authorization.get_secret_value(), max_age=APPROVAL_TTL_SECONDS)
            grant = ApprovalGrant.model_validate(claims)
        except (BadData, ValidationError):
            raise AuthorizationRejected("Approval is invalid or expired") from None
        check_expiry(grant)
        return grant


def verify_fixture(run: ReviewRun, current: Snapshot) -> tuple[AssigneeDiff, ...]:
    if run.snapshot.source != "fixture" or current.source != "fixture":
        raise AuthorizationRejected("Only fixture review execution is enabled")
    if (run.snapshot.project_key, run.snapshot.sprint_name) != (current.project_key, current.sprint_name):
        raise FixtureOutOfDate("The current fixture belongs to a different sprint")
    if not run.diff:
        raise AuthorizationRejected("The review has no assignment changes")
    previous = {issue.key: issue for issue in run.snapshot.issues}
    latest = {issue.key: issue for issue in current.issues}
    available = {member.account_id for member in current.members if member.available}
    for change in run.diff:
        original = previous.get(change.issue_key)
        if (original is None or original.assignee_id != change.before or original.state == "done"
                or original != latest.get(change.issue_key)
                or change.after not in available):
            raise FixtureOutOfDate("A reviewed issue or assignee changed. Create a fresh review.")
    return run.diff


def simulate_fixture(current: Snapshot, diff: tuple[AssigneeDiff, ...], applied_at: datetime) -> Snapshot:
    changed: dict[IssueKey, Label] = {item.issue_key: item.after for item in diff}
    result = tuple(
        issue.model_copy(update={"assignee_id": changed[issue.key], "updated_at": applied_at})
        if issue.key in changed else issue
        for issue in current.issues
    )
    return current.model_copy(update={"captured_at": applied_at, "issues": result})
