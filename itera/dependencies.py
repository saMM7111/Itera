"""Order work by prerequisites while keeping unresolved tickets visible."""

from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from heapq import heappop, heappush

from .snapshot import Snapshot


PRIORITY_ORDER = {"urgent": 0, "high": 1, "normal": 2, "low": 3}


@dataclass(frozen=True)
class BlockedIssue:
    issue_key: str
    unresolved_blockers: tuple[str, ...]
    missing_blockers: tuple[str, ...]


@dataclass(frozen=True)
class DependencyOrder:
    ordered_keys: tuple[str, ...]
    blocked_issues: tuple[BlockedIssue, ...]
    cycle_path: tuple[str, ...]


def order_dependencies(snapshot: Snapshot) -> DependencyOrder:
    done = {issue.key for issue in snapshot.issues if issue.state == "done"}
    pending = {issue.key: issue for issue in snapshot.issues if issue.key not in done}
    prerequisites = {
        key: tuple(sorted(set(pending[key].blockers) - done)) for key in sorted(pending)
    }
    sorter = TopologicalSorter(prerequisites)
    cycle_path: tuple[str, ...] = ()
    try:
        sorter.prepare()
    except CycleError as error:
        # The sorter can still return work outside the cycle and its dependents.
        cycle_path = tuple(error.args[1])

    ready: list[tuple[int, str]] = []
    ordered: list[str] = []
    while True:
        for key in sorter.get_ready():
            if key in pending:
                heappush(ready, (PRIORITY_ORDER[pending[key].priority], key))
        if not ready:
            break
        _, key = heappop(ready)
        ordered.append(key)
        sorter.done(key)

    resolved = set(ordered)
    blocked = tuple(
        BlockedIssue(
            issue_key=key,
            unresolved_blockers=tuple(blocker for blocker in blockers if blocker not in resolved),
            missing_blockers=tuple(blocker for blocker in blockers if blocker not in pending),
        )
        for key, blockers in prerequisites.items()
        if key not in resolved
    )
    return DependencyOrder(tuple(ordered), blocked, cycle_path)
