import argparse
import asyncio
import json
import os
from dataclasses import asdict
from pathlib import Path

from pydantic import ValidationError

from .analysis import analyze, sprint_readiness
from .dependencies import order_dependencies
from .fixtures import demo_snapshot
from .jira import JiraReadError, JiraScope, capture_jira, check_jira_issue
from .ollama import annotate
from .planner import plan_greedy, plan_weighted, rank_assignees
from .rebalance import plan_rebalanced
from .scenarios import Scenario, compare_scenario
from .snapshot import Snapshot


PLANNERS = {"greedy": plan_greedy, "weighted": plan_weighted, "rebalanced": plan_rebalanced}
ANALYSIS_MODES = ("triage", "risk", "standup")


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect a sprint snapshot.")
    parser.add_argument("command", choices=("snapshot", "dependencies", "plan", "jira", "jira-check", "what-if", "assignees",
                                            "readiness", *ANALYSIS_MODES),
                        nargs="?", default="snapshot")
    parser.add_argument("--snapshot", type=Path, help="Use a saved sprint snapshot JSON file.")
    parser.add_argument("--jira-scope", type=Path, help="Read Jira using a local scope JSON file.")
    parser.add_argument("--strategy", choices=PLANNERS, help="Select a strategy for plan.")
    parser.add_argument("--previous", type=Path, help="Compare standup changes to an earlier snapshot.")
    parser.add_argument("--ollama", action="store_true", help="Add optional annotations from local Ollama.")
    parser.add_argument("--leave", action="append", default=[], metavar="ACCOUNT", help="Mark a member unavailable in what-if.")
    parser.add_argument("--urgent", action="append", default=[], metavar="ISSUE", help="Make backlog work urgent in what-if.")
    parser.add_argument("--cut", action="append", default=[], metavar="ISSUE", help="Exclude unfinished work in what-if.")
    parser.add_argument("--budget", metavar="POINTS", help="Set the sprint budget in what-if.")
    parser.add_argument("--issue", metavar="ISSUE", help="Select the ticket for assignees or jira-check.")
    args = parser.parse_args()
    if args.strategy is not None and args.command != "plan":
        parser.error("--strategy requires the plan command")
    if args.previous is not None and args.command != "standup":
        parser.error("--previous requires the standup command")
    if args.ollama and args.command not in ANALYSIS_MODES:
        parser.error("--ollama requires triage, risk, or standup")
    if args.command != "what-if" and (args.leave or args.urgent or args.cut or args.budget is not None):
        parser.error("--leave, --urgent, --cut and --budget require the what-if command")
    if (args.command in {"assignees", "jira-check"}) != (args.issue is not None):
        parser.error("--issue is required for assignees and jira-check only")
    if args.command in {"jira", "jira-check"}:
        if args.jira_scope is None:
            parser.error("jira and jira-check require --jira-scope")
        if args.command == "jira" and args.snapshot is not None:
            parser.error("jira reads directly from Jira")
        if args.command == "jira-check" and args.snapshot is None:
            parser.error("jira-check requires a previously captured --snapshot")
        try:
            scope = JiraScope.model_validate_json(args.jira_scope.read_bytes())
        except OSError:
            parser.error("could not read the Jira scope file")
        except ValidationError:
            parser.error("Jira scope file does not match the Itera Jira scope schema")
        email, token = os.getenv("JIRA_EMAIL", ""), os.getenv("JIRA_API_TOKEN", "")
        try:
            if args.command == "jira":
                snapshot = asyncio.run(capture_jira(scope, email, token))
                print(snapshot.model_dump_json(indent=2))
            else:
                captured = Snapshot.model_validate_json(args.snapshot.read_bytes())
                issue = asyncio.run(check_jira_issue(scope, captured, args.issue, email, token))
                print(json.dumps({"dry_run": True, "status": "current", "issue_key": issue.key}, indent=2))
        except OSError:
            parser.error("could not read the snapshot file")
        except ValidationError:
            parser.error("snapshot file does not match the Itera snapshot schema")
        except JiraReadError as error:
            parser.error(str(error))
        return
    if args.jira_scope is not None:
        parser.error("--jira-scope requires jira or jira-check")
    try:
        snapshot = (
            Snapshot.model_validate_json(args.snapshot.read_bytes()) if args.snapshot else demo_snapshot()
        )
        previous = Snapshot.model_validate_json(args.previous.read_bytes()) if args.previous else None
    except OSError:
        parser.error("could not read the snapshot file")
    except ValidationError:
        parser.error("snapshot file does not match the Itera snapshot schema")

    if args.command == "dependencies":
        print(json.dumps(asdict(order_dependencies(snapshot)), indent=2))
    elif args.command == "plan":
        plan = PLANNERS[args.strategy or "greedy"](snapshot)
        print(json.dumps(asdict(plan), default=str, indent=2))
    elif args.command == "assignees":
        try:
            ranking = rank_assignees(snapshot, args.issue)
        except ValueError as error:
            parser.error(str(error))
        print(json.dumps(asdict(ranking), default=str, indent=2))
    elif args.command == "readiness":
        print(sprint_readiness(snapshot).model_dump_json(indent=2))
    elif args.command == "what-if":
        try:
            changes = Scenario(unavailable=args.leave, urgent=args.urgent, excluded=args.cut, budget_points=args.budget)
        except ValidationError:
            parser.error("Supply valid what-if changes, with a nonnegative budget and no conflicting issue keys")
        try:
            comparison = compare_scenario(snapshot, changes)
        except ValueError as error:
            parser.error(str(error))
        output = asdict(comparison)
        output["assumptions"] = changes.model_dump(mode="json")
        print(json.dumps(output, default=str, indent=2))
    elif args.command in ANALYSIS_MODES:
        report = asyncio.run(analyze(snapshot, args.command, previous=previous, model=annotate if args.ollama else None))
        print(report.model_dump_json(indent=2))
    else:
        print(snapshot.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
