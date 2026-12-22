import argparse
import json
from dataclasses import asdict
from pathlib import Path

from pydantic import ValidationError

from .dependencies import order_dependencies
from .fixtures import demo_snapshot
from .planner import plan_greedy
from .snapshot import Snapshot


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect a sprint snapshot.")
    parser.add_argument("command", choices=("snapshot", "dependencies", "plan"), nargs="?", default="snapshot")
    parser.add_argument("--snapshot", type=Path, help="Use a saved sprint snapshot JSON file.")
    args = parser.parse_args()
    try:
        snapshot = (
            Snapshot.model_validate_json(args.snapshot.read_bytes()) if args.snapshot else demo_snapshot()
        )
    except OSError:
        parser.error("could not read the snapshot file")
    except ValidationError:
        parser.error("snapshot file does not match the Itera snapshot schema")

    if args.command == "dependencies":
        print(json.dumps(asdict(order_dependencies(snapshot)), indent=2))
    elif args.command == "plan":
        print(json.dumps(asdict(plan_greedy(snapshot)), default=str, indent=2))
    else:
        print(snapshot.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
