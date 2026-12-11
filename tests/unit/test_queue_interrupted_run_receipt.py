"""A reaped queue lease must leave an honest, owner-only linked receipt."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import psycopg
import pytest
from fastapi import FastAPI, HTTPException

from forgeflow.api.dependencies import get_current_user
from forgeflow.api.hub_deps import resolve_tenant
from forgeflow.api.routers import runs
from forgeflow.queue.store import InMemoryTaskQueueStore
from forgeflow.rbac.models import UserContext


async def test_interrupted_queue_run_link_only_serves_owner_and_never_invents_evidence(monkeypatch):
    queue = InMemoryTaskQueueStore()
    run_id = "fixture-run-interrupted"
    task = queue.enqueue(
        "fixture-tenant",
        owner_id="fixture-owner",
        task={"intent": "Read the sample text"},
        idempotency_key="fixture",
        max_attempts=3,
    )
    now = datetime.now(UTC)
    assert queue.claim("fixture-worker", lease_seconds=60, now=now)
    assert queue.mark_running("fixture-tenant", task.id, "fixture-worker", run_id=run_id)
    assert queue.reap_expired_leases(now=now + timedelta(minutes=2)) == 1
    assert queue.get("fixture-tenant", task.id).status == "dead"
    assert not queue.claim("different-worker", now=now + timedelta(minutes=3))

    monkeypatch.setattr(runs, "load_run_header", AsyncMock(return_value=None))
    monkeypatch.setattr("forgeflow.queue.store.get_task_queue_store", lambda: queue)
    identity = {"tenant": "fixture-tenant", "user": "fixture-owner"}
    app = FastAPI()
    app.include_router(runs.router, prefix="/runs")
    app.dependency_overrides[resolve_tenant] = lambda: identity["tenant"]
    app.dependency_overrides[get_current_user] = lambda: UserContext(
        user_id=identity["user"], role="manager"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get(f"/runs/{run_id}")
        assert response.status_code == 200, response.text
        receipt = response.json()
        assert receipt["run_id"] == run_id
        assert receipt["status"] == "interrupted"
        assert receipt["outcome"] == "unknown"
        assert receipt["total_tokens"] is None and receipt["total_cost_usd"] is None
        assert (
            not receipt["detail_retained"]
            and not receipt["steps"]
            and not receipt["tool_invocations"]
        )
        lookup = Mock(wraps=queue.find_interrupted_run)
        monkeypatch.setattr(queue, "find_interrupted_run", lookup)
        assert (await client.get(f"/runs/{run_id}/recovery")).status_code == 404
        assert (await client.post(f"/runs/{run_id}/abort")).status_code == 404
        assert (await client.get(f"/runs/{run_id}/artifacts/missing")).status_code == 404
        lookup.assert_not_called()

        identity["user"] = "other-manager"
        assert (await client.get(f"/runs/{run_id}")).status_code == 404
        identity.update(user="fixture-owner", tenant="other-tenant")
        assert (await client.get(f"/runs/{run_id}")).status_code == 404


async def test_supplemental_queue_connection_failure_keeps_known_run_and_hides_unknown(
    monkeypatch,
):
    current = SimpleNamespace(tenant_id="fixture-tenant", status="running")
    workspace_read = AsyncMock(return_value=current)
    monkeypatch.setattr(runs, "load_run_header", workspace_read)

    def unavailable(tenant_id, run_id):
        raise psycopg.OperationalError("simulated test-only backend diagnostic")

    queue = SimpleNamespace(find_interrupted_run=unavailable)
    monkeypatch.setattr("forgeflow.queue.store.get_task_queue_store", lambda: queue)
    assert (
        await runs._load_run("fixture-run", "fixture-tenant", include_queue_receipt=True) is current
    )

    workspace_read.return_value = None
    with pytest.raises(HTTPException) as error:
        await runs._load_run("fixture-run", "fixture-tenant", include_queue_receipt=True)
    assert error.value.status_code == 404
    assert "simulated test-only backend diagnostic" not in error.value.detail


async def test_unexpected_queue_lookup_programming_error_is_not_hidden(monkeypatch):
    monkeypatch.setattr(runs, "load_run_header", AsyncMock(return_value=None))

    def bug(tenant_id, run_id):
        raise TypeError("synthetic programmer error")

    queue = SimpleNamespace(find_interrupted_run=bug)
    monkeypatch.setattr("forgeflow.queue.store.get_task_queue_store", lambda: queue)
    with pytest.raises(TypeError, match="synthetic programmer error"):
        await runs._load_run("fixture-run", "fixture-tenant", include_queue_receipt=True)
