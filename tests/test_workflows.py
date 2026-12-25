import json
import sys

import pytest

from itera.__main__ import main
from itera.fixtures import demo_snapshot
from itera.planner import rank_assignees


@pytest.mark.parametrize(("args", "check"), [
    (("triage",), lambda report: report["backlog"][0]["open_blockers"] == ["ITER-4"]),
    (("risk",), lambda report: any(item["kind"] == "workload" for item in report["evidence"])),
    (("plan", "--strategy", "rebalanced"), lambda report: len(report["reassignments"]) == 1),
    (("standup",), lambda report: report["status"] == "missing_history"),
    (("plan", "--strategy", "weighted"), lambda report: all(item["reason"] for item in report["deferred"])),
    (("assignees", "--issue", "ITER-9"), lambda report: "asha" in [item["account_id"] for item in report["excluded"]]),
    (("dependencies",), lambda report: report["ordered_keys"].index("ITER-4") < report["ordered_keys"].index("ITER-3")),
    (("what-if", "--leave", "asha"), lambda report: len(report["scenario"]["reassignments"]) == 2),
    (("readiness",), lambda report: any(
        item["kind"] == "missing_estimate" and item["issue_keys"] == ["ITER-5"] for item in report["decisions"]
    )),
])
def test_fixture_workflow_entry_points(args, check, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["itera", *args])
    main()
    assert check(json.loads(capsys.readouterr().out))


def test_fully_occupied_component_owner_is_excluded_from_backlog_ranking():
    snapshot = demo_snapshot()
    owner = snapshot.members[0].model_copy(update={"capacity_points": 30})
    snapshot = snapshot.model_copy(update={"members": (owner, *snapshot.members[1:])})

    result = rank_assignees(snapshot, "ITER-9")

    assert "asha" not in {item.account_id for item in result.candidates}
    assert {item.account_id: item.reason for item in result.excluded}["asha"] == "wip_limit"


def test_ranking_does_not_charge_a_committed_tickets_owner_twice():
    snapshot = demo_snapshot()
    issue = snapshot.issues[0]
    owner = snapshot.members[0].model_copy(update={"capacity_points": 5, "wip_limit": 1})
    snapshot = snapshot.model_copy(update={"issues": (issue,), "members": (owner,)})

    result = rank_assignees(snapshot, issue.key)

    assert result.candidates[0].account_id == "asha"
    assert result.candidates[0].remaining_capacity_fraction == 0
