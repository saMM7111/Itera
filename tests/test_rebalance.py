from itertools import product
from random import Random

from itera.fixtures import demo_snapshot
from itera.rebalance import plan_rebalanced
from itera.snapshot import Issue, Member


def test_demo_fixes_overload_with_one_change_before_planning_the_backlog():
    snapshot = demo_snapshot()
    result = plan_rebalanced(snapshot)

    assert result.status == "rebalanced"
    assert len(result.reassignments) == 1
    assert result.reassignments[0].current_assignee_id == "asha"
    assert result.reassignments[0].reason == "insufficient_capacity"
    assert result.sprint_plan is not None
    assert result.sprint_plan.known_committed_points == 10
    assert result.sprint_plan.proposed_points <= 25
    assert [issue.assignee_id for issue in snapshot.issues[:2]] == ["asha", "asha"]


def test_minimum_can_require_moving_a_second_ticket_to_make_room():
    snapshot = demo_snapshot()
    members = (
        Member(account_id="a", name="A", capacity_points=5, wip_limit=2, skills=("api",), available=False),
        Member(account_id="b", name="B", capacity_points=5, wip_limit=2, skills=("api", "data")),
        Member(account_id="c", name="C", capacity_points=5, wip_limit=2, skills=("data",)),
    )
    issues = tuple(
        Issue(key=f"ITER-{index}", summary="Synthetic work", updated_at=snapshot.captured_at, state="in_progress",
              points=points, assignee_id=owner, required_skills=(skill,))
        for index, (points, owner, skill) in enumerate(((5, "a", "api"), (3, "b", "data"), (2, "c", "data")), 1)
    )
    snapshot = snapshot.model_copy(update={"members": members, "issues": issues})

    result = plan_rebalanced(snapshot)

    assert [(change.issue_key, change.proposed_assignee_id, change.reason) for change in result.reassignments] == [
        ("ITER-1", "b", "unavailable"),
        ("ITER-2", "c", "makes_room"),
    ]
    reversed_team = snapshot.model_copy(update={"members": members[::-1], "issues": issues[::-1]})
    assert plan_rebalanced(reversed_team) == result


def test_missing_estimate_and_out_of_sprint_prerequisite_require_review():
    snapshot = demo_snapshot()
    issue = snapshot.issues[0].model_copy(update={"points": None})
    result = plan_rebalanced(snapshot.model_copy(update={"issues": (issue,)}))
    assert (result.status, result.reason, result.affected_issue_keys) == ("infeasible", "missing_estimates", (issue.key,))

    issue = snapshot.issues[0].model_copy(update={"blockers": ("ITER-6",)})
    result = plan_rebalanced(snapshot.model_copy(update={"issues": (issue, snapshot.issues[5])}))
    assert (result.status, result.reason, result.affected_issue_keys) == ("infeasible", "blocked_commitments", (issue.key,))
    assert result.sprint_plan is None


def test_search_limit_does_not_report_an_unproven_allocation(monkeypatch):
    monkeypatch.setattr("itera.rebalance.MAX_SEARCH_STATES", 2)

    result = plan_rebalanced(demo_snapshot())

    assert result.status == "search_limit"
    assert result.reassignments == ()
    assert result.sprint_plan is None


def test_minimum_change_count_matches_independent_exhaustive_check():
    random = Random(42)
    snapshot = demo_snapshot()
    for _ in range(30):
        members = tuple(
            Member(account_id=str(index), name=f"Member {index}", capacity_points=random.randint(1, 7),
                   wip_limit=random.randint(1, 3), available=random.choice((True, True, False)))
            for index in range(3)
        )
        issues = tuple(
            Issue(key=f"ITER-{index}", summary="Synthetic work", updated_at=snapshot.captured_at, state="todo",
                  points=random.randint(1, 4), assignee_id=random.choice(("0", "1", "2", None)))
            for index in range(1, 5)
        )
        valid_allocations = {}
        for owners in product(members, repeat=len(issues)):
            workloads = {member.account_id: [] for member in members}
            for issue, owner in zip(issues, owners, strict=True):
                workloads[owner.account_id].append(issue.points)
            if all(
                not workloads[member.account_id] or (
                    member.available and len(workloads[member.account_id]) <= member.wip_limit
                    and sum(workloads[member.account_id]) <= member.capacity_points
                ) for member in members
            ):
                valid_allocations[tuple(owner.account_id for owner in owners)] = sum(
                    issue.assignee_id != owner.account_id for issue, owner in zip(issues, owners, strict=True)
                )
        result = plan_rebalanced(snapshot.model_copy(update={"members": members, "issues": issues}))
        if valid_allocations:
            minimum = min(valid_allocations.values())
            assert result.status == ("rebalanced" if minimum else "balanced")
            assert len(result.reassignments) == minimum
            selected = {change.issue_key: change.proposed_assignee_id for change in result.reassignments}
            actual_owners = tuple(selected.get(issue.key, issue.assignee_id) for issue in issues)
            assert valid_allocations[actual_owners] == minimum
        else:
            assert result.status == "infeasible"
            assert result.reassignments == ()
