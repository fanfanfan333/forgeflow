"""A reaped queue lease must leave an honest, owner-only linked receipt."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI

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
        assert (await client.get(f"/runs/{run_id}/recovery")).status_code == 404

        identity["user"] = "other-manager"
        assert (await client.get(f"/runs/{run_id}")).status_code == 404
        identity.update(user="fixture-owner", tenant="other-tenant")
        assert (await client.get(f"/runs/{run_id}")).status_code == 404
