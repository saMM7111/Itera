from decimal import Decimal

import pytest
from pydantic import ValidationError

from itera.fixtures import demo_snapshot
from itera.snapshot import Issue, Snapshot


def test_fixture_is_stable_and_round_trips_through_the_input_contract():
    snapshot = demo_snapshot()

    assert snapshot == Snapshot.model_validate_json(snapshot.model_dump_json())
    assert snapshot.model_dump_json() == demo_snapshot().model_dump_json()
    assert snapshot.source == "fixture"
    assert len(snapshot.members) == 6
    assert len(snapshot.issues) == 30
    assert any(not member.available for member in snapshot.members)
    assert any(issue.points is None for issue in snapshot.issues)
    assert snapshot.issues[2].blockers == ("ITER-4",)
    assigned_points = sum(issue.points for issue in snapshot.issues[:2])
    assert assigned_points > snapshot.members[0].capacity_points


@pytest.mark.parametrize(("field", "error"), [
    ("issues", "Issue keys must be unique"),
    ("members", "Team account IDs must be unique"),
])
def test_snapshot_rejects_duplicate_ids(field, error):
    payload = demo_snapshot().model_dump(mode="json")
    payload[field].append(payload[field][0])

    with pytest.raises(ValidationError, match=error):
        Snapshot.model_validate(payload)


def test_estimates_keep_fractional_values_distinct_from_missing_and_zero():
    payload = demo_snapshot().issues[0].model_dump(mode="json")

    assert Issue.model_validate({**payload, "points": "1.25"}).points == Decimal("1.25")
    assert Issue.model_validate({**payload, "points": "0"}).points == 0
    assert Issue.model_validate({**payload, "points": None}).points is None
    with pytest.raises(ValidationError):
        Issue.model_validate({**payload, "points": "-1"})


def test_snapshot_and_records_are_immutable():
    snapshot = demo_snapshot()

    with pytest.raises(ValidationError, match="frozen"):
        snapshot.issues = ()
    with pytest.raises(ValidationError, match="frozen"):
        snapshot.members[0].available = False
