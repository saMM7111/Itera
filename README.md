# Itera

Itera helps sprint reviewers turn a Jira backlog into a feasible plan and inspect proposed assignment changes before approving them.

## Run the fixture

Install Python 3.13 and [uv](https://docs.astral.sh/uv/getting-started/installation/) `0.9.17`. The fixture uses synthetic data and requires no Jira or model credentials.

```sh
uv sync --locked
uv run --locked python -m itera
uv run --locked python -m itera dependencies
uv run --locked python -m itera plan
uv run --locked python -m pytest
```

The command prints a stable sprint snapshot with six team members and 30 tickets. The sample includes a blocked release, a missing estimate, an unavailable team member, and an overloaded assignee. Fixture and future Jira data use the same snapshot schema.

The dependency report orders eligible tickets after their prerequisites and exposes unresolved tickets, missing blockers, and a cycle path when present. Add `--snapshot path/to/snapshot.json` to inspect a saved snapshot.

The greedy baseline proposes new backlog assignments in dependency and priority order. It reserves points and work-in-progress slots for existing sprint commitments and explains each deferral. An unknown estimate on a committed ticket stops new allocations until the estimate is supplied.
