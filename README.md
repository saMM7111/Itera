# Itera

Itera helps sprint reviewers turn a Jira backlog into a feasible plan and inspect proposed assignment changes before approving them.

See [Open the browser workspace](#local-review-api) to run the dashboard locally.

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

See the [offline planner benchmark](benchmarks/README.md) for the 240-run comparison and reproduction commands.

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

Run a read-only freshness check on a ticket before reviewing its assignment. Use the same scope and a saved capture.

```sh
uv run --locked python -m itera jira-check --jira-scope .tooling/jira-scope.json --snapshot .tooling/jira-snapshot.json --issue ITER-1
```

The check reads the exact issue directly and confirms its project, current assignee, update timestamp, and open status. A changed or incomplete response exits with an error. A successful check describes the state at the time of the read. An edit by another Jira user can still occur afterward.

## Local review API

From the repository root in PowerShell, launch Itera and copy the generated local review token to your clipboard.

```powershell
.\Start-Itera.ps1 -CopyReviewToken
```

Keep the terminal open, visit [the local workspace](http://127.0.0.1:8000/), and paste the token. Itera renders the `.jinja` templates through the server. Compare team workload, simulate leave, inspect ranked alternatives, and follow evidence links to captured issues. Export the current preview as JSON with **Export dry run**. The [sample dry-run report](examples/fixture-leave-report.json) shows the proposal when Asha is unavailable.

To launch without using the clipboard, set `APP_ENV=local` and `ITERA_REVIEW_TOKEN` in the process environment and run `uv run --locked python -m itera.api`.

With PostgreSQL configured, **Save review** records the exact proposal and opens a bookmarkable review URL. On an open review, choose **Preview revision** and **Save revision** to create a new version. **Reject review** closes the current version and records a decision. A saved review can export its original diff after a restart. Use **New preview** to start fresh after rejection.

Send `Authorization: Bearer <token>` to `/api/*`. The service serves the synthetic sprint on loopback by default. Plan and scenario previews are computed in memory. Enable PostgreSQL to save review versions and their audit history. Jira execution requires explicit test-issue configuration.

| Method and path | Input | Result |
| --- | --- | --- |
| `GET /api/snapshot` | None | Sprint snapshot with `source` |
| `POST /api/plans` | `{"strategy":"weighted"}` | Plan using `greedy`, `weighted`, or `rebalanced` |
| `POST /api/scenarios` | `{"unavailable":["asha"]}` | Baseline, simulated plan, and proposal changes |
| `GET /api/assignees/ITER-9` | Issue key | Ranked candidates and exclusions |
| `GET /api/readiness` | None | Decisions that need review |
| `POST /api/reviews` | `{"strategy":"weighted"}` or `{"scenario":{"unavailable":["asha"]}}` | Saved version, input snapshot, proposal, and exact assignee diff |
| `GET /api/reviews/{review_id}` | Review UUID with optional `?version=1` | Exact saved version and status |
| `GET /api/reviews/{review_id}/diff` | Review UUID with optional `?version=1` | Exact assignee diff and version |
| `GET /api/reviews/{review_id}/audit` | Review UUID | Audit events in version and sequence order |
| `POST /api/reviews/{review_id}/revise` | Expected `version` and new `request` | New pending version with its own diff |
| `POST /api/reviews/{review_id}/reject` | Expected `version` | Rejected version and audit event |
| `POST /api/reviews/{review_id}/approve` | Expected `version` | Signed authorization for that exact review |
| `POST /api/reviews/{review_id}/apply` | Expected `version`, `authorization`, and optional `dry_run` | Verified diff by default. Explicit execution records a simulation or applies the configured Jira test assignment. |
| `POST /api/reviews/{review_id}/reconcile` | Expected `version` | Jira read-back for an interrupted or unverified assignment |
| `GET /api/reviews/{review_id}/execution` | Review UUID with optional `?version=1` | Stored fixture result and completion time |

The startup, readiness, and liveness probes are `/health/startup`, `/health/ready`, and `/health/live`. Ready also checks PostgreSQL when configured. `/metrics` exposes Prometheus data. These monitoring routes use no bearer token and are excluded from business HTTP metrics and routine access logs. Business requests emit JSON logs with a request ID and an OpenTelemetry trace ID. The local service has no remote trace exporter.

### Enable saved reviews

Use the pinned local PostgreSQL and Liquibase containers. Set distinct passwords for the migrator and the application in the process environment. Keep them stable while reusing the Compose volume. The migration runs separately from the application and must complete first.

```powershell
$env:ITERA_MIGRATION_PASSWORD = uv run --locked python -c 'import secrets; print(secrets.token_urlsafe(32))'
$env:DB_PASSWORD = uv run --locked python -c 'import secrets; print(secrets.token_urlsafe(32))'
$env:DB_HOST = '127.0.0.1'
$env:DB_PORT = '55432'
$env:DB_NAME = 'itera'
$env:DB_USER = 'itera_app'
docker compose up -d --wait db
docker compose run --rm migrate validate
docker compose run --rm migrate update
.\Start-Itera.ps1 -CopyReviewToken
```

Liquibase owns table and grant changes. The container bootstrap provisions the runtime login. That login can read and append review records. The migration owner has schema privileges. Restarting the service preserves the saved snapshot and diff. Revisions and rejections serialize on the review ID. A stale request gets HTTP `409`. Repeating a rejection of the same current version returns the existing decision. Fix schema issues with a follow-up changeset to preserve review history.

### Verify approval with the fixture sprint

With saved reviews configured, set a separate signing secret in the launcher shell. Set the execution flag to enable recording of simulated results.

```powershell
$env:ITERA_APPROVAL_SECRET = uv run --locked python -c 'import secrets; print(secrets.token_urlsafe(32))'
$env:ITERA_FIXTURE_APPLY_ENABLED = 'true'
.\Start-Itera.ps1 -CopyReviewToken
```

Save and inspect a proposal with assignment changes, then choose **Approve review**. Approval binds the authenticated local reviewer to the saved version, project, snapshot, and exact diff. The authorization expires after five minutes. Save a new version to approve again after expiry. Revising or rejecting an approved version withdraws its authorization.

Use **Simulate apply** to record the synthetic outcome in PostgreSQL. The **Simulated** status confirms completion. The approval and result appear in the audit history, and the execution endpoint returns the resulting fixture snapshot. Itera keeps the captured sprint as the source for future previews. Approval allows one recorded execution per version. For API callers, `/apply` defaults to verifying the diff. Recording a result requires `"dry_run": false` and the execution flag.

### Verify a Jira test assignment

Use a separate Scrum test project and an issue reserved for testing. Configure the test board and an assignable test user in the same local scope file used by the Jira capture command. Start the service with `ITERA_JIRA_SCOPE_FILE` pointing to that file and inject `JIRA_EMAIL` and `JIRA_API_TOKEN` from your local secret store. The service captures the live sprint at startup. Restart to take a fresh capture. [Atlassian MCP authentication setup](https://support.atlassian.com/atlassian-ai-gateway/docs/configure-authentication-via-api-token/)

For execution, enable saved reviews and signing as above, then set `ITERA_JIRA_APPLY_ISSUE` to the exact synthetic issue key before starting. The token also needs `write:jira:agent-interface` and the ability to assign that issue. A Jira review can authorize one assignment on the designated issue. The approved snapshot binds the site, project, board, and sprint. [Atlassian MCP tool scopes](https://support.atlassian.com/atlassian-ai-gateway/docs/supported-tools/)

1. Save a review in the dashboard or send `{"strategy":"rebalanced"}` to `POST /api/reviews`. Inspect the saved version and its exact diff.
2. With explicit approval for that assignment, send `{"version":1}` to the review's `/approve` endpoint using its actual version. Keep the returned authorization in memory and use it within five minutes.
3. Send the version and authorization to `/apply` for a read-only check. To dispatch the approved edit, send the same values with `"dry_run": false`.
4. Inspect the response and **Review history** in the dashboard. **Applied** means a Jira read confirmed the requested assignee. **Refused** means the attempt stopped before sending an edit. **Uncertain** means the outcome needs investigation. An interrupted attempt may remain **Applying**. These last two states block another dispatch for the same ticket.
5. Use **Check Jira outcome** or send the exact version to `/reconcile`. Reconciliation reads Jira and records confirmation only when the intended assignee appears and Jira's update timestamp is newer than the saved ticket. This confirms the observed state. The audit event distinguishes follow-up confirmation from immediate read-back. If the state remains unverified, dispatch stays blocked. An **Applying** attempt can be checked after the approval expires and the two-minute request window has passed. Reconciliation works with Jira writes disabled.

The Jira tool exposes a separate read and edit. A human or another integration can change the issue in between. Itera checks the live issue immediately before the edit, changes only the assignee, and reads the result back. The guard serializes Itera attempts sharing the review database. A restoration is a separate change and requires separate approval.

### Runtime settings

All settings are read at startup and require a restart to change. Non-sensitive values come from the process environment. Inject the bearer token from the local secret store when keeping it across sessions.

| Variable | Type and allowed values | Default | Classification and consumer |
| --- | --- | --- | --- |
| `APP_ENV` | `local` | Required | Non-sensitive. Review API profile |
| `SERVICE_NAME` | Lowercase service identifier | `itera` | Non-sensitive. Logs and traces |
| `APP_HOST` | `127.0.0.1` or `::1` | `127.0.0.1` | Non-sensitive. Uvicorn listener |
| `APP_PORT` | Integer from 1 to 65535 | `8000` | Non-sensitive. Uvicorn listener |
| `ITERA_REVIEW_TOKEN` | 32 to 128 URL-safe characters | Required | Secret. Reviewer authentication |
| `ITERA_APPROVAL_SECRET` | 32 to 128 URL-safe characters, distinct from the reviewer token | Unset | Secret. Signs fixture review authorizations with PostgreSQL configured |
| `ITERA_FIXTURE_APPLY_ENABLED` | `true` or `false` | `false` | Non-sensitive. Enables recording a simulated result with approval configured |
| `ITERA_JIRA_SCOPE_FILE` | Path to local Jira scope JSON | Unset | Non-sensitive. Enables captured Jira review mode |
| `ITERA_JIRA_APPLY_ISSUE` | Exact key of one synthetic issue in the configured project | Unset | Non-sensitive. Enables Jira writes for that test issue with PostgreSQL and signing configured |
| `JIRA_EMAIL` | Atlassian account email | Required with Jira scope | Account identifier. Atlassian MCP authentication |
| `JIRA_API_TOKEN` | Scoped Atlassian token | Required with Jira scope | Secret. Atlassian MCP authentication |
| `ITERA_BUILD_VERSION` | Release identifier up to 40 characters | `dev` | Non-sensitive. Build metric and trace resource |
| `ITERA_BUILD_COMMIT` | 7 to 40 lowercase hexadecimal characters or `unknown` | `unknown` | Non-sensitive. Build metric |
| `DB_HOST` | Hostname or IP address | Required when enabling history | Non-sensitive. PostgreSQL client |
| `DB_PORT` | Integer from 1 to 65535 | `5432` in the client, `55432` in Compose | Non-sensitive. Client and Compose loopback port |
| `DB_NAME` | PostgreSQL database identifier | Required when enabling history | Non-sensitive. PostgreSQL client |
| `DB_USER` | PostgreSQL role identifier | Required when enabling history | Non-sensitive. PostgreSQL client |
| `DB_PASSWORD` | Nonempty password | Required when enabling history | Secret. Runtime client and local role bootstrap |
| `ITERA_MIGRATION_PASSWORD` | PostgreSQL password | Required by Compose | Secret. Local migrator login and Liquibase |

### Metrics inventory

Itera maintainers own these local metrics. The HTTP middleware records method, code-defined route template or `unmatched`, and status code. Unsupported HTTP method names use `OTHER`. Application labels use the listed fixed operations and outcomes. Dashboards, recording rules, alert thresholds, and retention will be configured with deployment.

| Metric | Type and unit | Labels and purpose |
| --- | --- | --- |
| `application_build_info` | Gauge fixed at 1 | `version`, `commit`. Build identity |
| `http_server_requests_total` | Counter of requests | `method`, `route`, `status_code`. Volume and failures |
| `http_server_request_duration_seconds` | Histogram in seconds | `method`, `route`, `status_code`. Request latency |
| `http_server_requests_in_flight` | Gauge of requests | None. Current request count |
| `application_operations_total` | Counter of operations | `operation`, `outcome`. Review work outcomes |
| `application_operation_duration_seconds` | Histogram in seconds | `operation`, `outcome`. Review work latency |
| `application_operations_in_flight` | Gauge of operations | `operation`. Review work in progress |
| `application_dependency_requests_total` | Counter of calls | `dependency`, `operation`, `outcome`. PostgreSQL calls when history is configured |
| `application_dependency_request_duration_seconds` | Histogram in seconds | `dependency`, `operation`, `outcome`. PostgreSQL operation latency |
| `application_draining` | Gauge 0 or 1 | None. Uvicorn drain state |

Application operations are `plan`, `scenario`, `readiness`, `rank_assignees`, `create_review`, `revise_review`, `reject_review`, `approve_review`, `fixture_apply`, `jira_check`, `jira_apply`, and `jira_reconcile`. The `postgres` dependency uses `verify_schema`, `readiness`, `create_review`, `read_review`, `read_audit`, `revise_review`, `reject_review`, `approve_review`, `read_authorization`, `fixture_apply`, `read_execution`, `claim_jira_apply`, `finish_jira_apply`, `read_jira_reconciliation`, and `record_jira_reconciliation`. The `jira` dependency uses `capture`, `check_assignment`, `apply_assignment`, and `observe_assignment`. Outcomes are `success`, `error`, `timeout`, `cancelled`, and `rejected`. The Prometheus client also registers Python runtime, garbage collection, and process collectors where supported by the OS.
