import asyncio
import json
from datetime import timedelta

import httpx
import pytest

from itera.analysis import analyze
from itera.fixtures import demo_snapshot
from itera.ollama import annotate


def test_deterministic_triage_identifies_the_urgent_blocker_and_missing_estimate():
    report = asyncio.run(analyze(demo_snapshot(), "triage"))

    assert report.status == "deterministic"
    assert report.evidence[0].issue_keys == ("ITER-3", "ITER-4")
    assert any(item.kind == "missing_estimate" and item.issue_keys == ("ITER-5",) for item in report.evidence)


def test_risk_includes_cycle_evidence_and_capacity_pressure():
    snapshot = demo_snapshot()
    first = snapshot.issues[0].model_copy(update={"blockers": ("ITER-2",)})
    second = snapshot.issues[1].model_copy(update={"blockers": ("ITER-1",)})
    snapshot = snapshot.model_copy(update={"issues": (first, second)})

    report = asyncio.run(analyze(snapshot, "risk"))

    by_kind = {item.kind: item for item in report.evidence}
    assert set(by_kind["cycle"].issue_keys) == {"ITER-1", "ITER-2"}
    assert "10 known points exceed 8" in by_kind["workload"].detail


def test_standup_reports_only_observed_changes_and_rejects_unrelated_history():
    snapshot = demo_snapshot()
    previous = snapshot.model_copy(update={"captured_at": snapshot.captured_at - timedelta(days=1)})
    completed = snapshot.issues[0].model_copy(update={"state": "done"})
    updated = snapshot.model_copy(update={"issues": (completed, *snapshot.issues[1:])})

    report = asyncio.run(analyze(updated, "standup", previous=previous))

    assert len(report.evidence) == 1
    assert report.evidence[0].issue_keys == ("ITER-1",)
    assert "in_progress to done" in report.evidence[0].detail
    assert asyncio.run(analyze(updated, "standup")).status == "missing_history"
    other = previous.model_copy(update={"project_key": "OTHER"})
    assert asyncio.run(analyze(updated, "standup", previous=other)).status == "missing_history"


def test_local_model_emits_validated_annotations_over_http(monkeypatch):
    real_client = httpx.AsyncClient

    def transport(request):
        assert str(request.url) == "http://127.0.0.1:11434/api/chat"
        payload = json.loads(request.content)
        assert payload["model"] == "qwen3:4b"
        assert payload["format"]["properties"]["annotations"]
        assert "tools" not in payload
        evidence = json.loads(payload["messages"][1]["content"])["evidence"]
        assert evidence[0]["issue_keys"] == ["ITER-3", "ITER-4"]
        data = {"annotations": [{"issue_keys": ["ITER-3", "ITER-4"], "note": "Review the blocker ITER-4."}]}
        return httpx.Response(200, json={"message": {"content": json.dumps(data)}})

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(transport), **kwargs)
    )
    report = asyncio.run(analyze(demo_snapshot(), "triage", model=annotate))
    assert report.status == "model"
    assert report.annotations[0].issue_keys == ("ITER-3", "ITER-4")


@pytest.mark.parametrize("response", [
    "not-json",
    '{"annotations":[{"issue_keys":["UNKNOWN-1"],"note":"Unexpected reference."}]}',
    '{"annotations":[{"issue_keys":["ITER-3"],"note":"Inspect UNKNOWN-1."}]}',
    '{"annotations":[{"issue_keys":["ITER-3"],"note":"Inspect unknown-1."}]}',
    '{"annotations":[{"issue_keys":["ITER-3"],"note":"Use api.","inferred_component":"api"}]}',
])
def test_invalid_annotations_leave_deterministic_evidence_available(response):
    async def model(_):
        return response

    snapshot = demo_snapshot()
    report = asyncio.run(analyze(snapshot, "triage", model=model))

    assert report.status == "invalid_model_output"
    assert report.evidence == asyncio.run(analyze(snapshot, "triage")).evidence
    assert not report.annotations


def test_component_suggestion_must_use_a_known_component_for_a_missing_component_ticket():
    snapshot = demo_snapshot()
    issue = snapshot.issues[5].model_copy(update={"component": None})
    snapshot = snapshot.model_copy(update={"issues": (issue,)})

    async def model(model_input):
        assert model_input.evidence[0].summary == issue.summary
        assert "web" in model_input.component_choices
        return '{"annotations":[{"issue_keys":["ITER-6"],"note":"Review the web component.","inferred_component":"web"}]}'

    report = asyncio.run(analyze(snapshot, "triage", model=model))
    assert report.status == "model"
    assert report.annotations[0].inferred_component == "web"


def test_model_timeout_leaves_existing_analysis_and_no_history_skips_call(monkeypatch):
    monkeypatch.setattr("itera.analysis.MODEL_TIMEOUT_SECONDS", 0.01)
    calls = []

    async def model(model_input):
        calls.append(model_input.mode)
        await asyncio.sleep(1)
        raise AssertionError("model should have timed out")

    snapshot = demo_snapshot()
    assert asyncio.run(analyze(snapshot, "standup", model=model)).status == "missing_history"
    result = asyncio.run(analyze(snapshot, "risk", model=model))

    assert result.status == "model_unavailable"
    assert result.evidence
    assert calls == ["risk"]


def test_model_connection_failure_keeps_triage_available():
    async def model(_):
        raise httpx.ConnectError("Synthetic connection error")

    result = asyncio.run(analyze(demo_snapshot(), "triage", model=model))

    assert result.status == "model_unavailable"
    assert result.evidence
    assert not result.annotations
