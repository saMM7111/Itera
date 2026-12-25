import pytest

from itera.fixtures import demo_snapshot
from itera.scenarios import Scenario, compare_scenario


def test_leave_replans_committed_work_and_preserves_the_input_snapshot():
    snapshot = demo_snapshot()
    original = snapshot.model_dump_json()

    result = compare_scenario(snapshot, Scenario(unavailable=("asha",)))

    assert result.baseline.status == result.scenario.status == "rebalanced"
    assert len(result.baseline.reassignments) == 1
    assert len(result.scenario.reassignments) == 2
    assert result.scenario.sprint_plan is not None
    assert all(
        item.proposed_assignee_id != "asha"
        for item in (*result.scenario.reassignments, *result.scenario.sprint_plan.assignments)
    )
    assert result.proposal_changes
    assert snapshot.model_dump_json() == original


def test_priority_changes_and_scope_cuts_respect_remaining_dependencies():
    result = compare_scenario(demo_snapshot(), Scenario(urgent=("ITER-21",), excluded=("ITER-4",)))

    assert result.scenario.sprint_plan is not None
    assert result.scenario.sprint_plan.assignments[0].issue_key == "ITER-21"
    by_key = {item.issue_key: item for item in result.scenario.sprint_plan.deferred}
    assert by_key["ITER-3"].reason == "blocked"
    assert by_key["ITER-3"].blockers == ("ITER-4",)
    assert "ITER-4" not in by_key


def test_budget_below_commitments_reports_infeasibility_without_a_misleading_diff():
    result = compare_scenario(demo_snapshot(), Scenario(budget_points=9))

    assert result.original_budget_points == 35
    assert result.scenario.reason == "sprint_budget"
    assert result.scenario.sprint_plan is None
    assert result.proposal_changes is None


@pytest.mark.parametrize(("changes", "error"), [
    (Scenario(unavailable=("missing-account",)), "member marked unavailable is absent"),
    (Scenario(urgent=("ITER-1",)), "Only backlog issues"),
    (Scenario(excluded=("ITER-999",)), "Only unfinished issues"),
])
def test_scenarios_reject_unknown_or_inapplicable_changes(changes, error):
    with pytest.raises(ValueError, match=error):
        compare_scenario(demo_snapshot(), changes)
