"""A rejected execution must leave the accepted run's checkpoint untouched."""

from types import SimpleNamespace

import pytest

from forgeflow.runtime import input_scope, recovery, run_lease
from forgeflow.runtime.execution_budget import current_budget
from forgeflow.runtime.orchestrator import RequestContext, TaskCreate, run_task


async def test_lease_denial_neither_sets_context_nor_writes_recovery(monkeypatch, tmp_path):
    async def prepare(task, ctx):
        return SimpleNamespace()

    monkeypatch.setattr(input_scope, "prepare_input_scope", prepare)
    monkeypatch.setattr(recovery, "input_versions", lambda scope: {})
    monkeypatch.setattr(recovery, "unsupported_reason", lambda *a: False)
    path = tmp_path / "recovery.sqlite"
    make_store = recovery.RecoveryStore
    store = make_store(path)
    monkeypatch.setattr(recovery, "RecoveryStore", lambda: store)
    ctx = RequestContext(tenant_id="tenant", user_id="user", role="admin")
    current = run_lease.InMemoryRunLeaseStore()
    current.acquire("tenant", "shared-run", "live-owner", 60)
    monkeypatch.setattr(run_lease, "get_run_lease_store", lambda: current)
    store.save("tenant", "user", "shared-run", {"messages": ["live checkpoint"]})
    before = store.get("tenant", "user", "shared-run")
    task = TaskCreate(intent="contending run")
    task._enable_recovery = True
    with pytest.raises(run_lease.RunLeaseHeldError):
        await run_task(task, ctx, run_id="shared-run", lease_owner="rejected-owner")
    assert store.get("tenant", "user", "shared-run") == before
    assert recovery.current_recovery.get() is None
    assert current_budget.get() is None
    assert input_scope.current_input_scope.get() is None
