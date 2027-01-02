from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from itera.benchmark import SCENARIOS, STRATEGIES, measure_plan, run_benchmark
from itera.planner import Assignment, plan_greedy
from itera.rebalance import plan_rebalanced
from itera.snapshot import Issue, Member, Snapshot


def small_snapshot():
    stamp = datetime(2026, 12, 28, tzinfo=UTC)
    return Snapshot(
        source="fixture", project_key="TEST", sprint_name="Hand-checked sprint",
        captured_at=stamp, budget_points=5,
        members=(Member(account_id="dev", name="Dev", skills=("api",), capacity_points=5, wip_limit=2),),
        issues=(
            Issue(key="TEST-1", summary="Prerequisite", updated_at=stamp, points=2, required_skills=("api",)),
            Issue(key="TEST-2", summary="Follow-up", updated_at=stamp, points=3, required_skills=("api",),
                  priority="urgent", blockers=("TEST-1",)),
        ),
    )


def test_benchmark_checks_feasibility_independently_of_the_planner():
    snapshot = small_snapshot()
    plan = plan_greedy(snapshot)
    measured = measure_plan(snapshot, plan)
    assert measured["accepted"] and measured["feasible_backlog_points"] == 5
    assert measured["high_priority_deferred"] == 0

    bad = replace(plan, assignments=(
        Assignment("TEST-2", None, "stranger", Decimal(3)),
        Assignment("TEST-1", None, "dev", Decimal(2)),
    ))
    scored = measure_plan(snapshot, bad)
    assert not scored["accepted"] and scored["feasible_backlog_points"] == 0
    assert scored["high_priority_deferred"] == 1
    assert scored["violations"] == ["TEST-2:prerequisite_not_scheduled_first", "TEST-2:unavailable_or_unknown_owner"]


def test_benchmark_scores_an_infeasible_commitment_without_accepting_it():
    snapshot = small_snapshot()
    issue = snapshot.issues[0].model_copy(update={"state": "todo", "assignee_id": "dev"})
    impossible = snapshot.model_copy(update={"issues": (issue, snapshot.issues[1]), "budget_points": Decimal(1)})
    score = measure_plan(impossible, plan_rebalanced(impossible))
    assert score["planner_status"] == "infeasible" and score["reason"] == "sprint_budget"
    assert score["accepted"] is False and score["violations"] == []
    assert score["high_priority_deferred"] == 1


def test_pilot_compares_exactly_the_same_snapshot_for_all_strategies():
    runs = run_benchmark((1,))["runs"]
    assert len(runs) == len(SCENARIOS) * len(STRATEGIES)
    for scenario in SCENARIOS:
        paired = [row for row in runs if row["scenario"] == scenario]
        assert {row["strategy"] for row in paired} == set(STRATEGIES)
        assert len({row["input_sha256"] for row in paired}) == 1
