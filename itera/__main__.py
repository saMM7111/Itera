import argparse
import asyncio
import json
import os
from dataclasses import asdict
from pathlib import Path

from pydantic import ValidationError

from .analysis import analyze
from .dependencies import order_dependencies
from .fixtures import demo_snapshot
from .jira import JiraReadError, JiraScope, capture_jira
from .ollama import annotate
from .planner import plan_greedy, plan_weighted
from .rebalance import plan_rebalanced
from .snapshot import Snapshot


PLANNERS = {"greedy": plan_greedy, "weighted": plan_weighted, "rebalanced": plan_rebalanced}
ANALYSIS_MODES = ("triage", "risk", "standup")


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect a sprint snapshot.")
    parser.add_argument("command", choices=("snapshot", "dependencies", "plan", "jira", *ANALYSIS_MODES),
                        nargs="?", default="snapshot")
    parser.add_argument("--snapshot", type=Path, help="Use a saved sprint snapshot JSON file.")
    parser.add_argument("--jira-scope", type=Path, help="Read Jira using a local scope JSON file.")
    parser.add_argument("--strategy", choices=PLANNERS, help="Select a strategy for plan.")
    parser.add_argument("--previous", type=Path, help="Compare standup changes to an earlier snapshot.")
    parser.add_argument("--ollama", action="store_true", help="Add optional annotations from local Ollama.")
    args = parser.parse_args()
    if args.strategy is not None and args.command != "plan":
        parser.error("--strategy requires the plan command")
    if args.previous is not None and args.command != "standup":
        parser.error("--previous requires the standup command")
    if args.ollama and args.command not in ANALYSIS_MODES:
        parser.error("--ollama requires triage, risk, or standup")
    if args.command == "jira":
        if args.jira_scope is None or args.snapshot is not None:
            parser.error("jira requires --jira-scope and reads directly from Jira")
        try:
            scope = JiraScope.model_validate_json(args.jira_scope.read_bytes())
            snapshot = asyncio.run(capture_jira(scope, os.getenv("JIRA_EMAIL", ""), os.getenv("JIRA_API_TOKEN", "")))
        except OSError:
            parser.error("could not read the Jira scope file")
        except ValidationError:
            parser.error("Jira scope file does not match the Itera Jira scope schema")
        except JiraReadError as error:
            parser.error(str(error))
        print(snapshot.model_dump_json(indent=2))
        return
    if args.jira_scope is not None:
        parser.error("--jira-scope requires the jira command")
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
    elif args.command in ANALYSIS_MODES:
        report = asyncio.run(analyze(snapshot, args.command, previous=previous, model=annotate if args.ollama else None))
        print(report.model_dump_json(indent=2))
    else:
        print(snapshot.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
