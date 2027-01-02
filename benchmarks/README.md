# Offline planner comparison

The three planners each ran on the same 80 synthetic snapshots. Eight scenarios used ten held-out seeds each. A separate seed exercised all scenarios before the full run.

| Strategy | Accepted drafts / 80 | Drafts with violations | Feasible backlog points | High-priority tickets deferred | Mean utilization spread in accepted drafts | Committed reassignments | p95 runtime |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Greedy | 48 | 32 | 506 | 279 | 38.7 pp | 0 | 0.227 ms |
| Weighted | 48 | 32 | 503 | 282 | 56.7 pp | 0 | 0.295 ms |
| Rebalanced | 72 | 0 | 718 | 218 | 50.8 pp | 24 | 0.450 ms |

Rebalancing scheduled more feasible backlog points than greedy in 24 paired cases, tied in 53, and scheduled fewer in 3. It recovered all 10 component-overload cases and all 10 leave cases. It also recovered four capacity-cut cases. Its eight refusals or infeasible outcomes kept those drafts out of the totals. Weighted scheduling tied greedy in 77 cases and scheduled fewer points in 3.

Greedy and weighted retain existing commitments. Each produced 35 constraint violations across 32 drafts, including overloaded or unavailable owners, unknown committed estimates, and over-budget commitments. The benchmark rejects those drafts as whole sprint plans. Mean utilization spread uses each strategy's accepted cases, so the table includes a different mix of cases for rebalancing.

## Reproduce

Run from the repository root with Python 3.13 and the locked dependencies.

```sh
uv run --locked python -m itera.benchmark --pilot
uv run --locked python -m itera.benchmark --output benchmarks/planner-results.json
```

The report records the scenario, seed, exact input hash, strategy, constraint violations, and runtime for each run. The source hashes identify the planner and generator used. The seeds `91001` through `91010` are reserved for this report. Seed `1` is the pilot. The scenarios cover balanced demand, skill scarcity, component-owner overload, sudden leave, dependency cycles, missing estimates, mid-sprint urgent work, and capacity cuts. The missing-estimate and capacity-cut cases vary between repairable and infeasible inputs.

An independent scorer checks the full planned sprint for availability, skills, point capacity, work-in-progress limits, budget, estimates, and prerequisite order. Feasible backlog points count new work from accepted drafts. Unaccepted cases contribute zero feasible backlog points and count every urgent or high-priority backlog ticket as deferred. Utilization spread is the difference between the highest and lowest share of point capacity among available members, expressed in percentage points. Reassignments count changes to existing commitments in accepted drafts.

Runtime is one local planner execution per case, with generation, scoring, and output excluded. The p95 uses the nearest rank. Timings vary by machine. This run used synthetic inputs throughout. Jira, model calls, and manual triage were outside its scope.

[Full results and paired outcomes](planner-results.json)
