"""Reproduce the offline, paired comparison of Itera's three planners."""

import argparse
import json
import platform
from collections import Counter, defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from graphlib import CycleError, TopologicalSorter
from hashlib import sha256
from math import ceil
from pathlib import Path
from random import Random
from statistics import mean
from time import perf_counter_ns

from .planner import SprintPlan, plan_greedy, plan_weighted
from .rebalance import MAX_SEARCH_ISSUES, MAX_SEARCH_STATES, RebalancedPlan, plan_rebalanced
from .snapshot import Issue, Member, Snapshot


SCENARIOS = (
    "balanced_demand", "skill_scarcity", "component_owner_overload", "sudden_leave",
    "dependency_cycle", "missing_estimates", "mid_sprint_urgent", "capacity_cut",
)
HELD_OUT_SEEDS = tuple(range(91001, 91011))
STRATEGIES = {"greedy": plan_greedy, "weighted": plan_weighted, "rebalanced": plan_rebalanced}
CAPTURED_AT = datetime(2026, 12, 28, 9, tzinfo=UTC)


def benchmark_snapshot(scenario: str, seed: int) -> Snapshot:
    random = Random(seed)
    members = [
        Member(account_id="alex", name="Alex", skills=("api", "data"), owned_components=("api",),
               capacity_points=9, wip_limit=3),
        Member(account_id="blair", name="Blair", skills=("api", "web"),
               capacity_points=9, wip_limit=3),
        Member(account_id="casey", name="Casey", skills=("web", "data"), owned_components=("web",),
               capacity_points=9, wip_limit=3),
        Member(account_id="devon", name="Devon", skills=("data", "api"), owned_components=("data",),
               capacity_points=9, wip_limit=3),
    ]
    issues = [
        Issue(key=f"BENCH-{number}", summary=f"Committed {skill} work {number}", updated_at=CAPTURED_AT,
              points=random.choice((2, 3, 4)), required_skills=(skill,), component=skill,
              assignee_id=member.account_id, state="in_progress")
        for number, (member, skill) in enumerate(zip(members, ("api", "api", "web", "data")), start=1)
    ]
    for number in range(5, 19):
        skill = random.choice(("api", "web", "data"))
        issues.append(Issue(
            key=f"BENCH-{number}", summary=f"Backlog {skill} work {number}", updated_at=CAPTURED_AT,
            points=random.choice((1, 2, 3, 5)), required_skills=(skill,), component=skill,
            preferred_skills=(random.choice(("api", "web", "data")),),
            priority=random.choice(("urgent", "high", "normal", "normal", "low")),
            blockers=(f"BENCH-{number - 1}",) if number > 5 and random.randrange(4) == 0 else (),
        ))
    budget = random.randint(23, 27)

    match scenario:
        case "balanced_demand":
            pass
        case "skill_scarcity":
            members[0] = members[0].model_copy(update={"skills": (*members[0].skills, "security")})
            for index in (4, 7, 11):
                issues[index] = issues[index].model_copy(update={"required_skills": ("security",), "priority": "high"})
        case "component_owner_overload":
            issues[0] = issues[0].model_copy(update={"points": Decimal(6)})
            issues[1] = issues[1].model_copy(update={"assignee_id": "alex", "points": Decimal(5)})
        case "sudden_leave":
            members[0] = members[0].model_copy(update={"available": False})
        case "dependency_cycle":
            issues[4] = issues[4].model_copy(update={"blockers": ("BENCH-6",)})
            issues[5] = issues[5].model_copy(update={"blockers": ("BENCH-5",)})
        case "missing_estimates":
            index = 1 if seed % 2 else 5
            issues[index] = issues[index].model_copy(update={"points": None})
        case "mid_sprint_urgent":
            issues[4] = issues[4].model_copy(update={"priority": "urgent", "points": Decimal(3)})
            budget = 18
        case "capacity_cut":
            members[0] = members[0].model_copy(update={"capacity_points": Decimal(2)})
            budget = 10 if seed % 2 else 18
        case _:
            raise ValueError("Unknown planner benchmark scenario")
    return Snapshot(source="fixture", project_key="BENCH", sprint_name=f"{scenario} {seed}",
                    captured_at=CAPTURED_AT, budget_points=budget, members=tuple(members), issues=tuple(issues))


def measure_plan(snapshot: Snapshot, result: SprintPlan | RebalancedPlan) -> dict:
    """Score the whole draft independently of the planner's eligibility code."""
    issues = {issue.key: issue for issue in snapshot.issues}
    members = {member.account_id: member for member in snapshot.members}
    backlog = {key for key, issue in issues.items() if issue.state == "backlog"}
    committed = {key: issue.assignee_id for key, issue in issues.items() if issue.state in {"todo", "in_progress"}}
    urgent = {key for key in backlog if issues[key].priority in {"urgent", "high"}}
    plan = result if isinstance(result, SprintPlan) else result.sprint_plan
    status = "proposed" if isinstance(result, SprintPlan) else result.status
    reason = None if isinstance(result, SprintPlan) else result.reason
    violations: set[str] = set()
    points: defaultdict[str | None, Decimal] = defaultdict(Decimal)
    selected: dict[str, str] = {}
    if plan is not None:
        owners = committed.copy()
        moves = () if isinstance(result, SprintPlan) else result.reassignments
        for assignments, allowed, destination in ((moves, committed, owners), (plan.assignments, backlog, selected)):
            seen: set[str] = set()
            for assignment in assignments:
                key = assignment.issue_key
                if key not in allowed or key in seen:
                    violations.add(f"{key}:unexpected_or_duplicate_assignment")
                    continue
                seen.add(key)
                issue = issues[key]
                if assignment.current_assignee_id != issue.assignee_id or assignment.points != issue.points:
                    violations.add(f"{key}:changed_assignment_input")
                destination[key] = assignment.proposed_assignee_id
        owners.update(selected)
        slots = Counter(owners.values())
        for key, account in owners.items():
            issue = issues[key]
            member = members.get(account) if account is not None else None
            if issue.points is None:
                violations.add(f"{key}:missing_estimate")
            else:
                points[account] += issue.points
            if member is None or not member.available:
                violations.add(f"{key}:unavailable_or_unknown_owner")
            elif not set(issue.required_skills).issubset(member.skills):
                violations.add(f"{key}:missing_skill")
        for account, member in members.items():
            if points[account] > member.capacity_points:
                violations.add(f"{account}:capacity")
            if slots[account] > member.wip_limit:
                violations.add(f"{account}:work_in_progress_limit")
        if sum(points.values()) > snapshot.budget_points:
            violations.add("sprint:budget")
        if plan.proposed_points != sum(issues[key].points or 0 for key in selected):
            violations.add("sprint:reported_backlog_points")

        done = {key for key, issue in issues.items() if issue.state == "done"}
        eligible = done | set(committed)
        committed_dependencies = {}
        for key in committed:
            blockers = set(issues[key].blockers) - done
            if blockers - set(committed):
                violations.add(f"{key}:unplanned_prerequisite")
            committed_dependencies[key] = blockers & set(committed)
        try:
            tuple(TopologicalSorter(committed_dependencies).static_order())
        except CycleError:
            violations.add("sprint:committed_dependency_cycle")
        for key in selected:
            if set(issues[key].blockers) - eligible:
                violations.add(f"{key}:prerequisite_not_scheduled_first")
            eligible.add(key)

    accepted = plan is not None and not violations
    utilization = [float(points[member.account_id] / member.capacity_points)
                   for member in members.values() if member.available and member.capacity_points > 0]
    return {
        "planner_status": status, "reason": reason, "accepted": accepted,
        "violations": sorted(violations),
        "proposed_backlog_points": float(plan.proposed_points) if plan is not None else 0,
        "feasible_backlog_points": float(sum(issues[key].points or 0 for key in selected)) if accepted else 0,
        "high_priority_backlog": len(urgent),
        "high_priority_deferred": len(urgent - selected.keys()) if accepted else len(urgent),
        "utilization_spread": max(utilization) - min(utilization) if accepted and utilization else None,
        "committed_reassignments": len(result.reassignments) if isinstance(result, RebalancedPlan) and accepted else 0,
    }


def run_benchmark(seeds: tuple[int, ...] = HELD_OUT_SEEDS) -> dict:
    records = []
    for scenario in SCENARIOS:
        for seed in seeds:
            snapshot = benchmark_snapshot(scenario, seed)
            fingerprint = sha256(snapshot.model_dump_json().encode()).hexdigest()
            for strategy, planner in STRATEGIES.items():
                started = perf_counter_ns()
                outcome = planner(snapshot)
                elapsed_ms = (perf_counter_ns() - started) / 1_000_000
                records.append({
                    "scenario": scenario, "seed": seed, "input_sha256": fingerprint, "strategy": strategy,
                    **measure_plan(snapshot, outcome), "runtime_ms": round(elapsed_ms, 6),
                })

    summaries = {}
    for strategy in STRATEGIES:
        runs = [row for row in records if row["strategy"] == strategy]
        spreads = [row["utilization_spread"] for row in runs if row["utilization_spread"] is not None]
        runtimes = sorted(row["runtime_ms"] for row in runs)
        summaries[strategy] = {
            "accepted_runs": sum(row["accepted"] for row in runs),
            "runs_with_violations": sum(bool(row["violations"]) for row in runs),
            "violation_count": sum(len(row["violations"]) for row in runs),
            "feasible_backlog_points": sum(row["feasible_backlog_points"] for row in runs),
            "high_priority_deferred": sum(row["high_priority_deferred"] for row in runs),
            "mean_utilization_spread_on_accepted_runs": round(mean(spreads), 6) if spreads else None,
            "committed_reassignments": sum(row["committed_reassignments"] for row in runs),
            "p95_runtime_ms": runtimes[ceil(0.95 * len(runtimes)) - 1],
        }
    pairs = {}
    for row in records:
        pairs.setdefault((row["scenario"], row["seed"]), {})[row["strategy"]] = row
    paired = {}
    for strategy in ("weighted", "rebalanced"):
        deltas = [
            pair[strategy]["feasible_backlog_points"] - pair["greedy"]["feasible_backlog_points"]
            for pair in pairs.values()
        ]
        paired[strategy] = {
            "improved": sum(delta > 0 for delta in deltas), "tied": sum(delta == 0 for delta in deltas),
            "regressed": sum(delta < 0 for delta in deltas), "mean_backlog_points_delta": round(mean(deltas), 6),
        }
    sources = ("benchmark.py", "dependencies.py", "planner.py", "rebalance.py", "snapshot.py")
    return {
        "schema": 1, "seeds": seeds, "scenarios": SCENARIOS,
        "python": platform.python_version(), "platform": platform.system(),
        "rebalanced_search": {"max_states": MAX_SEARCH_STATES, "max_issues": MAX_SEARCH_ISSUES},
        "source_sha256": {name: sha256(Path(__file__).with_name(name).read_text(encoding="utf-8").encode()).hexdigest()
                          for name in sources},
        "summaries": summaries, "paired_against_greedy": paired, "runs": records,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pilot", action="store_true", help="Run all scenarios with one separate pilot seed.")
    parser.add_argument("--output", type=Path, help="Write the JSON report to this file.")
    args = parser.parse_args()
    report = json.dumps(run_benchmark((1,) if args.pilot else HELD_OUT_SEEDS), indent=2)
    if args.output is None:
        print(report)
    else:
        args.output.write_text(report + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
