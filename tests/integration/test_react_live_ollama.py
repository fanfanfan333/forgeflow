"""Opt-in test through run_task against a real local Ollama, without PostgreSQL.

Launch Ollama, install a tool-capable local tag, then run:
    FORGEFLOW_LIVE_OLLAMA=1 OLLAMA_MODEL=qwen3:4b \
        python -m pytest tests/integration/test_react_live_ollama.py -q

Set FORGEFLOW_OLLAMA_NON_TOOL_MODEL (e.g. tinyllama) to exercise the server's
tool-capability rejection as well. No model responses are mocked or replayed.
"""

from __future__ import annotations

import os
import socket
import uuid

import httpx
import pytest

from forgeflow.config import get_settings
from forgeflow.runtime.orchestrator import RequestContext, TaskCreate, run_task

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(os.getenv("FORGEFLOW_LIVE_OLLAMA") != "1", reason="requires real Ollama"),
]


@pytest.fixture
def ollama_settings(monkeypatch: pytest.MonkeyPatch, tmp_path):
    monkeypatch.setenv("RESOURCE_STORE_ROOT", str(tmp_path / "resources"))
    monkeypatch.setenv("STORAGE_BACKEND", "memory")
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("AGENT_RUNTIME_MODE", "react")
    monkeypatch.setenv("MODEL_FALLBACK_CHAIN", "ollama")
    monkeypatch.setenv("OLLAMA_THINK", "false")
    get_settings.cache_clear()
    settings = get_settings()
    monkeypatch.setattr(settings, "ollama_model_strong", settings.ollama_model)
    with httpx.Client(trust_env=False, timeout=5) as client:
        response = client.get(f"{settings.ollama_base_url.rstrip('/')}/api/version")
        response.raise_for_status()
        assert response.json()["version"], "Ollama must identify itself before running the tests"
    yield settings
    get_settings.cache_clear()


async def _run(**context):
    return await run_task(
        TaskCreate(
            intent="用一句中文概括下列客户反馈：七月完成十次交付，全部准时。",
            workflow_type="generic",
            context={"text": "七月完成十次交付，全部准时。", "retry_max_attempts": 1, **context},
        ),
        RequestContext(tenant_id="t-live-ollama", user_id="live-ollama-test", role="admin"),
    )


def _assert_model_failure(handle, code: str):
    detail = handle.detail
    llm = detail["llm"]
    assert handle.status == "failed"
    assert detail.get("runtime_mode") == "react"
    assert detail["replans"] == 0
    assert llm["failure_code"] == code
    assert not llm.get("degraded")
    assert detail["errors"] and str(detail["errors"][0]).strip()
    assert not detail["tool_invocations"]


async def test_missing_model_fails_without_a_deterministic_plan(ollama_settings, monkeypatch):
    missing_tag = f"forgeflow-test-missing-{uuid.uuid4().hex}:latest"
    monkeypatch.setattr(ollama_settings, "ollama_model", missing_tag)
    monkeypatch.setattr(ollama_settings, "ollama_model_strong", missing_tag)
    handle = await _run()
    _assert_model_failure(handle, "ollama_model_not_found")
    assert not handle.detail["total_tokens"]


async def test_unreachable_ollama_fails_without_a_deterministic_plan(ollama_settings, monkeypatch):
    # Reserve an unused local port without listening, so no fake server responds.
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
        monkeypatch.setattr(ollama_settings, "ollama_base_url", f"http://127.0.0.1:{port}")
        handle = await _run()
        _assert_model_failure(handle, "model_unavailable")
        assert not handle.detail["total_tokens"]


async def test_real_model_produces_an_answer(ollama_settings):
    handle = await _run()
    detail = handle.detail
    llm = detail["llm"]
    assert handle.status == "completed", detail.get("errors")
    assert detail["total_tokens"] > 0
    assert any(
        m["llm_type"] == "chat-ollama" and m["model"] == ollama_settings.ollama_model
        for m in llm["models"]
    )
    assert not llm.get("degraded")
    assert str(llm["final_answer"]["text"]).strip()


async def test_real_ollama_timeout_is_reported_as_timeout(ollama_settings):
    handle = await _run(model_timeout_seconds=0.001)
    _assert_model_failure(handle, "model_unavailable")
    assert handle.detail["llm"]["model_error_kind"] == "timeout"
    assert "超时" in handle.detail["errors"][0]


async def test_non_tool_model_fails_with_a_capability_error(ollama_settings, monkeypatch):
    model = os.getenv("FORGEFLOW_OLLAMA_NON_TOOL_MODEL")
    if not model:
        pytest.skip("set FORGEFLOW_OLLAMA_NON_TOOL_MODEL to an installed non-tool Ollama tag")
    monkeypatch.setattr(ollama_settings, "ollama_model", model)
    monkeypatch.setattr(ollama_settings, "ollama_model_strong", model)
    _assert_model_failure(await _run(), "model_tool_calling_unsupported")
