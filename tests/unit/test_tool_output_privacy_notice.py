"""Privacy notices are based on actual masking, not policy guesses."""

import json
from unittest.mock import AsyncMock

import pytest

from forgeflow.api.routers import runs
from forgeflow.runtime.orchestrator import RunRecord
from forgeflow.runtime.tool_executor import ToolInvocation, _sanitize_invocation
from forgeflow.workspace.detail import build_detail, restore_detail


def _record(payload):
    return ToolInvocation(
        run_id="fixture-run",
        step_id="fixture-step",
        agent_id=None,
        tool="textfile.inspect",
        arguments_hash="a" * 64,
        tenant_id="fixture-tenant",
        data_scope=None,
        policy_decision="allow",
        approval_id=None,
        status="ok",
        executed=True,
        invoked=True,
        development_stub=False,
        provider="stdlib",
        summary="Read file",
        result_ref="b" * 32,
        latency_ms=1.0,
        error=None,
        started_at="2026-12-11T00:00:00Z",
        payload=payload,
        grade={"post": {"level": "high", "reasons": ["synthetic digest heuristic"]}},
    )


def _run(invocations):
    return RunRecord(
        run_id="fixture-run",
        thread_id="fixture-thread",
        tenant_id="fixture-tenant",
        agent_id=None,
        status="completed",
        outcome="succeeded",
        intent="Read the attached sample",
        steps=[],
        errors=[],
        created_at="2026-12-11T00:00:00Z",
        tool_invocations=invocations,
    )


def test_actual_masking_marks_sanitized_tool_output():
    value = "FAKE-ONLY-PAPER-LANTERN"
    invocation = _record({"structure": {"preview": [f"Verification token: {value}"]}})
    record = _sanitize_invocation(invocation).to_dict()
    assert record["payload"]["structure"]["preview"] == ["Verification token=***"]
    assert value not in json.dumps(record)
    assert record["output_redacted"] is True
    assert _sanitize_invocation(invocation).to_dict()["output_redacted"] is True


@pytest.mark.parametrize(
    "payload",
    [
        {"digest": "a" * 64, "preview": ("The bird is a jade heron.",)},
        {"preview": ["Verification token: ***"]},
        {"access_token": "***"},
    ],
)
def test_unmodified_information_has_no_notice_despite_grade(payload):
    record = _sanitize_invocation(_record(payload)).to_dict()
    assert not record.get("output_redacted")


async def test_api_history_preserves_notice_when_invocation_is_beyond_projection_cap(monkeypatch):
    ordinary = _sanitize_invocation(_record({"preview": "A jade heron."})).to_dict()
    masked = _sanitize_invocation(_record({"access_token": "FAKE-ONLY-PAPER-LANTERN"})).to_dict()
    original = _run([ordinary] * 201 + [masked])
    live = AsyncMock(return_value=original)
    monkeypatch.setattr(runs, "_load_run", live)
    assert (await runs.get_run("fixture-run", tenant="fixture-tenant")).tool_output_redacted is True

    history = build_detail(original)
    assert not any(row.get("output_redacted") for row in history["tool_invocations"])
    restored = _run([])
    assert restore_detail(restored, history)
    live.return_value = restored
    result = await runs.get_run("fixture-run", tenant="fixture-tenant")
    assert result.status == "completed"
    assert result.tool_output_redacted is True
    assert "FAKE-ONLY-PAPER-LANTERN" not in result.model_dump_json()

    live.return_value = _run([ordinary])
    assert (await runs.get_run("fixture-run", tenant="fixture-tenant")).tool_output_redacted is False


async def test_other_run_redaction_does_not_leak_into_current_notice(monkeypatch):
    masked = _sanitize_invocation(_record({"access_token": "FAKE-ONLY-PAPER-LANTERN"}))
    masked.run_id = "different-run"
    record = _run([masked.to_dict()])
    monkeypatch.setattr(runs, "_load_run", AsyncMock(return_value=record))
    assert build_detail(record)["tool_output_redacted"] is False
    assert (await runs.get_run("fixture-run", tenant="fixture-tenant")).tool_output_redacted is False
