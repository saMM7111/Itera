# Itera

Itera helps sprint reviewers turn a Jira backlog into a feasible plan and inspect proposed assignment changes before approving them.

## Run the fixture

Install Python 3.13 and [uv](https://docs.astral.sh/uv/getting-started/installation/) `0.9.17`. The fixture uses synthetic data and requires no Jira or model credentials.

```sh
uv sync --locked
uv run --locked python -m itera
uv run --locked python -m itera dependencies
uv run --locked python -m itera plan
uv run --locked python -m itera plan --strategy weighted
uv run --locked python -m itera plan --strategy rebalanced
uv run --locked python -m pytest
```

The command prints a stable sprint snapshot with six team members and 30 tickets. The sample includes a blocked release, a missing estimate, an unavailable team member, and an overloaded assignee. Fixture and future Jira data use the same snapshot schema.

The dependency report orders eligible tickets after their prerequisites and exposes unresolved tickets, missing blockers, and a cycle path when present. Add `--snapshot path/to/snapshot.json` to inspect a saved snapshot.

The greedy baseline proposes new backlog assignments in dependency and priority order. It reserves points and work-in-progress slots for existing sprint commitments and explains each deferral. An unknown estimate on a committed ticket stops new allocations until the estimate is supplied.

The weighted strategy uses the same eligibility rules. It gives up to four points for preferred skills, three for component ownership, two for keeping the current assignee, and up to one for the share of capacity left after assignment. Account ID breaks equal scores. Each recommendation includes the score and an alternative when the team has one.

The rebalanced strategy first finds the fewest owner changes needed to fit committed work within capacity and WIP limits. Filling an unassigned ticket counts as one change. It then runs the weighted planner against the revised workload and returns the exact changes for review. An already feasible sprint keeps its current owners. Missing estimates, blocked commitments, and infeasible allocations are reported for review. A search that exceeds 100 committed issues or 50,000 states reports `search_limit` with no proposed changes.

Use `what-if` to compare proposals under a change to staffing, priority, or scope. Flags can be combined. Exclusions leave dependencies intact so removing a prerequisite still blocks its dependents.

```sh
uv run --locked python -m itera what-if --leave asha
uv run --locked python -m itera what-if --urgent ITER-21 --cut ITER-15 --budget 28
```

The comparison includes both plans and the changed assumptions. `proposal_changes` compares proposed owners when both plans are feasible and is `null` otherwise. Simulations use a copy of the snapshot and make no Jira calls.

## Inspect a sprint

```sh
uv run --locked python -m itera triage
uv run --locked python -m itera risk
uv run --locked python -m itera standup --snapshot current.json --previous previous.json
uv run --locked python -m itera assignees --issue ITER-9
uv run --locked python -m itera readiness
```

Triage lists the backlog by priority, then puts estimated, unblocked work first within each priority. Risk reports dependency cycles, unavailable assignees, excess points, and WIP limits. Standup compares two snapshots of the same sprint and reports when comparable history is missing. Evidence includes Jira issue keys.

Assignee ranking shows the score or exclusion reason for each configured team member against the current committed workload. Sprint readiness identifies open blockers, missing estimates, unassigned commitments, and capacity or budget decisions. Both reports use the saved snapshot and make no Jira calls.

Start Ollama and run `ollama pull qwen3:4b` before using `--ollama`. The CLI sends up to 12 evidence records to `127.0.0.1:11434` and allows up to 120 seconds. Triage can suggest a known component from the summary when a ticket has no single planning component. Suggestions are labelled `inferred_component`. The CLI retains deterministic findings when Ollama is unavailable or returns invalid evidence references. The model receives no credentials or write capabilities.

## Read a Jira test sprint

The Jira command reads the active sprint on the configured Scrum board and the project's unscheduled backlog. It uses Atlassian MCP v2 and needs API token authentication enabled by the Jira organization. Supply `JIRA_EMAIL` and the secret `JIRA_API_TOKEN` through your local process environment. Use the `read:jira:agent-interface` and `search:jira:agent-interface` scopes with access to the test project. See [Atlassian's API token setup](https://support.atlassian.com/atlassian-ai-gateway/docs/configure-authentication-via-api-token/) and [tool scope list](https://support.atlassian.com/atlassian-ai-gateway/docs/supported-tools/).

Save the scope JSON in the ignored `.tooling/` directory. Replace the example site, project, board, and team details with your test values.

```json
{
  "site": "example.atlassian.net",
  "project_key": "ITER",
  "board_id": 1,
  "budget_points": 20,
  "members": [{
    "account_id": "test-account-id",
    "name": "Test Engineer",
    "skills": ["api"],
    "capacity_points": 8,
    "wip_limit": 2
  }]
}
```

Set `estimate_field_id` and `estimate_field_name` together to map the site's Jira story-point field. Missing estimates stay unknown. The import recognizes Jira's standard `Blocks` links and retains only the inward blocker. Dependencies on issues absent from the snapshot stay unresolved.

```sh
uv run --locked python -m itera jira --jira-scope .tooling/jira-scope.json > .tooling/jira-snapshot.json
uv run --locked python -m itera dependencies --snapshot .tooling/jira-snapshot.json
```

`JIRA_EMAIL` and `JIRA_API_TOKEN` are required for each live capture and have no defaults. Keep credentials in your local secret store and inject them into the capture process. Keep exported Jira snapshots out of Git.
