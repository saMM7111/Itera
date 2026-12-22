from collections import Counter, defaultdict
from decimal import Decimal

from itera.fixtures import demo_snapshot
from itera.planner import DeferredIssue, plan_greedy


def test_fixture_plan_is_repeatable_and_respects_assignment_constraints():
    snapshot = demo_snapshot()
    plan = plan_greedy(snapshot)
    members = {member.account_id: member for member in snapshot.members}
    issues = {issue.key: issue for issue in snapshot.issues}
    points = defaultdict(Decimal)
    slots = Counter()
    included = {issue.key for issue in snapshot.issues if issue.state != "backlog"}
    for issue in snapshot.issues:
        if issue.state in {"todo", "in_progress"} and issue.assignee_id is not None:
            points[issue.assignee_id] += issue.points
            slots[issue.assignee_id] += 1

    assert plan == plan_greedy(snapshot)
    assert plan.assignments
    assert plan.known_committed_points + plan.proposed_points <= snapshot.budget_points
    for assignment in plan.assignments:
        issue = issues[assignment.issue_key]
        member = members[assignment.proposed_assignee_id]
        points[member.account_id] += assignment.points
        slots[member.account_id] += 1

        assert issue.key not in included
        assert set(issue.blockers).issubset(included)
        assert member.available
        assert set(issue.required_skills).issubset(member.skills)
        assert points[member.account_id] <= member.capacity_points
        assert slots[member.account_id] <= member.wip_limit
        included.add(issue.key)

    assert DeferredIssue("ITER-5", "missing_estimate") in plan.deferred
    assert len(included) + len(plan.deferred) == len(issues)


def test_selection_defers_work_when_its_prerequisite_cannot_be_assigned():
    snapshot = demo_snapshot()
    blocker = snapshot.issues[3].model_copy(update={"required_skills": ("unavailable_skill",)})
    urgent_issue = snapshot.issues[2]
    snapshot = snapshot.model_copy(update={"issues": (urgent_issue, blocker)})

    plan = plan_greedy(snapshot)

    assert plan.assignments == ()
    assert plan.deferred == (
        DeferredIssue("ITER-4", "no_eligible_member"),
        DeferredIssue("ITER-3", "blocked", ("ITER-4",)),
    )


def test_unknown_commitment_estimate_prevents_overbooking():
    snapshot = demo_snapshot()
    active = snapshot.issues[0].model_copy(update={"points": None})
    backlog = snapshot.issues[3]
    snapshot = snapshot.model_copy(update={"issues": (active, backlog)})

    plan = plan_greedy(snapshot)

    assert plan.committed_issues_missing_estimates == (active.key,)
    assert plan.assignments == ()
    assert plan.deferred == (DeferredIssue(backlog.key, "unknown_committed_estimates"),)


def test_zero_capacity_member_cannot_receive_a_zero_point_ticket():
    snapshot = demo_snapshot()
    unavailable_capacity = snapshot.members[0].model_copy(update={"capacity_points": Decimal(0)})
    backlog = snapshot.issues[1].model_copy(update={"points": Decimal(0), "state": "backlog"})
    snapshot = snapshot.model_copy(update={"members": (unavailable_capacity,), "issues": (backlog,)})

    plan = plan_greedy(snapshot)

    assert plan.assignments == ()
    assert plan.deferred == (DeferredIssue(backlog.key, "no_eligible_member"),)
