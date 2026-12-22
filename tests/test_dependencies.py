from itera.dependencies import BlockedIssue, order_dependencies
from itera.fixtures import demo_snapshot
from itera.snapshot import Issue, Snapshot


def test_prerequisite_precedes_urgent_work_and_releases_its_priority():
    snapshot = demo_snapshot()
    order = order_dependencies(snapshot)

    assert order.ordered_keys.index("ITER-4") + 1 == order.ordered_keys.index("ITER-3")
    assert order.ordered_keys.index("ITER-6") < order.ordered_keys.index("ITER-7")
    assert order.cycle_path == ()
    assert order.blocked_issues == ()


def test_cycle_reports_a_closed_path_and_excludes_transitive_dependents():
    snapshot = demo_snapshot()
    base = snapshot.issues[0]
    issues = (
        base.model_copy(update={"blockers": ("ITER-2",)}),
        base.model_copy(update={"key": "ITER-2", "blockers": ("ITER-1",)}),
        base.model_copy(update={"key": "ITER-3", "blockers": ("ITER-1",)}),
        base.model_copy(update={"key": "ITER-4"}),
    )

    order = order_dependencies(snapshot.model_copy(update={"issues": issues}))

    assert order.ordered_keys == ("ITER-4",)
    assert order.cycle_path[0] == order.cycle_path[-1]
    assert set(order.cycle_path) == {"ITER-1", "ITER-2"}
    assert order.blocked_issues[-1] == BlockedIssue("ITER-3", ("ITER-1",), ())


def test_missing_blocker_is_not_assumed_done():
    snapshot = demo_snapshot()
    payload = snapshot.issues[0].model_dump()
    issues = (
        Issue.model_validate({**payload, "blockers": ["OTHER-1"]}),
        Issue.model_validate({**payload, "key": "ITER-2", "blockers": ["ITER-1"]}),
    )

    order = order_dependencies(Snapshot.model_validate({**snapshot.model_dump(), "issues": issues}))

    assert order.ordered_keys == ()
    assert order.cycle_path == ()
    assert order.blocked_issues == (
        BlockedIssue("ITER-1", ("OTHER-1",), ("OTHER-1",)),
        BlockedIssue("ITER-2", ("ITER-1",), ()),
    )


def test_completed_issue_satisfies_prerequisite_without_taking_a_sprint_slot():
    snapshot = demo_snapshot()
    done = snapshot.issues[0].model_copy(update={"state": "done"})
    dependent = snapshot.issues[1].model_copy(update={"blockers": (done.key,)})

    order = order_dependencies(snapshot.model_copy(update={"issues": (done, dependent)}))

    assert order.ordered_keys == (dependent.key,)
    assert order.blocked_issues == ()
