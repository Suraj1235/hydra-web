import asyncio
from datetime import timedelta

import pytest

from hydra_aci.runtime.budgets import BudgetExceeded, RuntimeBudgets
from hydra_aci.runtime.fsm import LifecycleEvent, LifecycleState
from hydra_aci.runtime.session import HydraSessionRuntime, RuntimeLease


@pytest.mark.asyncio
async def test_session_snapshot_is_immutable_and_redaction_safe():
    runtime = HydraSessionRuntime(
        workspace_id="workspace",
        session_id="session",
        tenant_id="tenant",
        target="https://example.com/path?token=secret",
        allowed_origins=("https://example.com",),
        auth_handles=("vault:login",),
        goal="use password=secret to inspect account",
    )

    snapshot = runtime.snapshot()

    assert snapshot.state is LifecycleState.CREATED
    assert snapshot.target == "https://example.com/path"
    assert snapshot.auth_handles == ("vault:login",)
    assert not hasattr(snapshot, "goal")
    assert "secret" not in repr(snapshot)
    with pytest.raises((AttributeError, TypeError)):
        snapshot.state = LifecycleState.READY


@pytest.mark.asyncio
async def test_close_releases_each_lease_exactly_once_and_reaches_closed():
    released = []

    async def release(name):
        await asyncio.sleep(0)
        released.append(name)

    runtime = HydraSessionRuntime(
        workspace_id="w",
        session_id="s",
        tenant_id="t",
        target="https://example.com",
        allowed_origins=("https://example.com",),
    )
    await runtime.add_lease(RuntimeLease("browser", lambda: release("browser")))
    await runtime.add_lease(RuntimeLease("http", lambda: release("http")))
    await runtime.apply(LifecycleEvent.DISCOVER)

    await asyncio.gather(runtime.close(), runtime.close())

    assert runtime.snapshot().state is LifecycleState.CLOSED
    assert sorted(released) == ["browser", "http"]


@pytest.mark.asyncio
async def test_startup_failure_and_running_task_cancellation_still_close():
    cancelled = asyncio.Event()

    async def background():
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    runtime = HydraSessionRuntime(
        workspace_id="w",
        session_id="failed",
        tenant_id="t",
        target="https://example.com",
        allowed_origins=("https://example.com",),
    )
    task = await runtime.add_task(background())
    await runtime.apply(LifecycleEvent.FAIL, failure="startup failed: token=secret")
    await runtime.close()

    assert task.cancelled()
    assert cancelled.is_set()
    snapshot = runtime.snapshot()
    assert snapshot.state is LifecycleState.CLOSED
    assert snapshot.failure == "startup failed: [REDACTED]"


@pytest.mark.asyncio
async def test_runtime_snapshot_tracks_versions_route_drift_and_full_budgets():
    runtime = HydraSessionRuntime(
        workspace_id="w",
        session_id="stateful",
        tenant_id="t",
        target="https://example.com",
        allowed_origins=("https://example.com",),
    )
    runtime.update_route(page_url="https://example.com/app", route="/app")
    runtime.replace_registry({"capabilities": {"read": {"confidence": 0.9}}})
    runtime.replace_route_graph({"nodes": ["/", "/app"]})
    runtime.bump_drift_generation()
    runtime.increment_telemetry("requests", 2)
    await runtime.apply(LifecycleEvent.DISCOVER)

    snapshot = runtime.snapshot()
    assert snapshot.catalog_version == 1
    assert snapshot.event_version >= 1
    assert snapshot.page_url == "https://example.com/app"
    assert snapshot.route == "/app"
    assert snapshot.drift_generation == 1
    assert snapshot.registry["capabilities"]["read"]["confidence"] == 0.9
    assert snapshot.route_graph["nodes"] == ("/", "/app")
    assert snapshot.telemetry == {"requests": 2}
    with pytest.raises(TypeError):
        snapshot.registry["capabilities"]["read"]["confidence"] = 0.1
    assert set(snapshot.budgets.limits) == {
        "probes", "time", "requests", "bytes", "catalog", "events", "memory"
    }


@pytest.mark.asyncio
async def test_runtime_has_one_execution_lock_and_cancellation_scope():
    runtime = HydraSessionRuntime(
        workspace_id="w",
        session_id="coordination",
        tenant_id="t",
        target="https://example.com",
        allowed_origins=("https://example.com",),
    )
    assert runtime.execution_lock is runtime.execution_lock
    assert not runtime.cancelled
    await runtime.cancel()
    assert runtime.cancelled
    assert runtime.snapshot().state is LifecycleState.CANCELLED
    await runtime.close()
    assert runtime.snapshot().state is LifecycleState.CLOSED


@pytest.mark.asyncio
async def test_expired_deadline_rejects_new_tasks_and_still_closes():
    runtime = HydraSessionRuntime(
        workspace_id="w",
        session_id="deadline",
        tenant_id="t",
        target="https://example.com",
        allowed_origins=("https://example.com",),
        deadline=timedelta(seconds=-1),
    )

    coroutine = asyncio.sleep(0)
    with pytest.raises(TimeoutError, match="deadline"):
        await runtime.add_task(coroutine)
    coroutine.close()
    await runtime.close()
    assert runtime.snapshot().state is LifecycleState.CLOSED


@pytest.mark.asyncio
async def test_lease_release_is_exactly_once_even_when_called_directly_and_on_close():
    releases = 0

    async def release():
        nonlocal releases
        releases += 1

    lease = RuntimeLease("shared", release)
    await asyncio.gather(lease.release(), lease.release())
    runtime = HydraSessionRuntime(
        workspace_id="w",
        session_id="lease",
        tenant_id="t",
        target="https://example.com",
        allowed_origins=("https://example.com",),
    )
    await runtime.add_lease(lease)
    await runtime.close()
    assert releases == 1


@pytest.mark.asyncio
async def test_cleanup_transitions_are_internal_and_cannot_bypass_close():
    runtime = HydraSessionRuntime(
        workspace_id="w",
        session_id="internal-cleanup",
        tenant_id="t",
        target="https://example.com",
        allowed_origins=("https://example.com",),
    )

    for event in (LifecycleEvent.CLOSE, LifecycleEvent.CLOSED):
        with pytest.raises(ValueError, match="internal|close"):
            await runtime.apply(event)

    assert runtime.snapshot().state is LifecycleState.CREATED
    await runtime.close()
    assert runtime.snapshot().state is LifecycleState.CLOSED


@pytest.mark.asyncio
async def test_cancel_from_failed_cancels_tasks_and_remains_cleanup_safe():
    stopped = asyncio.Event()

    async def background():
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    runtime = HydraSessionRuntime(
        workspace_id="w",
        session_id="failed-cancel",
        tenant_id="t",
        target="https://example.com",
        allowed_origins=("https://example.com",),
    )
    task = await runtime.add_task(background())
    await runtime.apply(LifecycleEvent.FAIL, failure="failed")

    await runtime.cancel()

    assert task.cancelled()
    assert stopped.is_set()
    assert runtime.snapshot().state is LifecycleState.CANCELLED
    await runtime.close()


@pytest.mark.asyncio
async def test_lease_is_retryable_until_release_callback_succeeds():
    attempts = 0

    async def release():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("temporary close failure")

    lease = RuntimeLease("retryable", release)
    with pytest.raises(RuntimeError, match="temporary"):
        await lease.release()

    assert lease.released is False
    await lease.release()
    await lease.release()
    assert lease.released is True
    assert attempts == 2


@pytest.mark.asyncio
async def test_close_is_bounded_and_retries_unsuccessful_cleanup():
    release_gate = asyncio.Event()

    async def release():
        await release_gate.wait()

    runtime = HydraSessionRuntime(
        workspace_id="w",
        session_id="bounded-close",
        tenant_id="t",
        target="https://example.com",
        allowed_origins=("https://example.com",),
        close_timeout=0.02,
    )
    lease = await runtime.add_lease(RuntimeLease("blocked", release))

    with pytest.raises(TimeoutError, match="cleanup"):
        await asyncio.wait_for(runtime.close(), timeout=0.2)

    assert lease.released is False
    assert runtime.snapshot().state is LifecycleState.CLOSING
    release_gate.set()
    await runtime.close()
    assert lease.released is True
    assert runtime.snapshot().state is LifecycleState.CLOSED


@pytest.mark.asyncio
async def test_cancelling_close_caller_does_not_cancel_shared_cleanup():
    release_started = asyncio.Event()
    release_gate = asyncio.Event()
    releases = 0

    async def release():
        nonlocal releases
        releases += 1
        release_started.set()
        await release_gate.wait()

    runtime = HydraSessionRuntime(
        workspace_id="w",
        session_id="shielded-close",
        tenant_id="t",
        target="https://example.com",
        allowed_origins=("https://example.com",),
        close_timeout=1,
    )
    await runtime.add_lease(RuntimeLease("browser", release))

    caller = asyncio.create_task(runtime.close())
    await release_started.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller

    release_gate.set()
    await runtime.close()
    assert releases == 1
    assert runtime.snapshot().state is LifecycleState.CLOSED


@pytest.mark.asyncio
async def test_add_task_does_not_wait_for_coroutine_to_start(monkeypatch):
    original_create_task = asyncio.create_task

    def create_cancelled_task(coroutine):
        task = original_create_task(coroutine)
        task.cancel()
        return task

    monkeypatch.setattr("hydra_aci.runtime.session.asyncio.create_task", create_cancelled_task)
    runtime = HydraSessionRuntime(
        workspace_id="w",
        session_id="prestart-cancel",
        tenant_id="t",
        target="https://example.com",
        allowed_origins=("https://example.com",),
    )

    task = await asyncio.wait_for(runtime.add_task(asyncio.sleep(0)), timeout=0.1)
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()


@pytest.mark.asyncio
async def test_deadline_actively_cancels_running_tasks():
    stopped = asyncio.Event()

    async def background():
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    runtime = HydraSessionRuntime(
        workspace_id="w",
        session_id="active-deadline",
        tenant_id="t",
        target="https://example.com",
        allowed_origins=("https://example.com",),
        deadline=0.02,
    )
    task = await runtime.add_task(background())

    await asyncio.wait_for(stopped.wait(), timeout=0.5)
    assert task.cancelled()
    assert runtime.cancelled
    assert runtime.snapshot().state is LifecycleState.CANCELLED
    await runtime.close()


@pytest.mark.asyncio
async def test_time_budget_actively_cancels_an_idle_session():
    budgets = RuntimeBudgets(
        probes=1,
        time=0.02,
        requests=1,
        bytes=100,
        catalog=1,
        events=10,
        memory=1024,
    )
    runtime = HydraSessionRuntime(
        workspace_id="w",
        session_id="idle-time-budget",
        tenant_id="t",
        target="https://example.com",
        allowed_origins=("https://example.com",),
        budgets=budgets,
    )

    await asyncio.sleep(0.05)

    assert runtime.cancelled
    assert runtime.snapshot().state is LifecycleState.CANCELLED
    await runtime.close()


@pytest.mark.asyncio
async def test_failure_transition_rolls_back_failure_when_event_commit_fails(monkeypatch):
    runtime = HydraSessionRuntime(
        workspace_id="w",
        session_id="transition-transaction",
        tenant_id="t",
        target="https://example.com",
        allowed_origins=("https://example.com",),
    )

    def fail_record(*args, **kwargs):
        raise RuntimeError("event commit failed")

    monkeypatch.setattr(runtime._events, "record", fail_record)
    with pytest.raises(RuntimeError, match="event commit"):
        await runtime.apply(LifecycleEvent.FAIL, failure="password=secret")

    snapshot = runtime.snapshot()
    assert snapshot.state is LifecycleState.CREATED
    assert snapshot.failure is None
    assert snapshot.budgets.usage["events"] == 0


def test_registry_and_route_updates_are_transactional_and_strictly_json():
    budgets = RuntimeBudgets(
        probes=1,
        time=10,
        requests=1,
        bytes=100,
        catalog=1,
        events=0,
        memory=1024,
    )
    runtime = HydraSessionRuntime(
        workspace_id="w",
        session_id="catalog-transaction",
        tenant_id="t",
        target="https://example.com",
        allowed_origins=("https://example.com",),
        budgets=budgets,
    )

    with pytest.raises(BudgetExceeded, match="events"):
        runtime.replace_registry({"capability": "read"})

    snapshot = runtime.snapshot()
    assert snapshot.registry == {}
    assert snapshot.catalog_version == 0
    assert snapshot.budgets.usage["catalog"] == 0

    for update in (
        lambda: runtime.replace_registry({"callback": lambda: None}),
        lambda: runtime.replace_route_graph({"node": object()}),
    ):
        with pytest.raises((TypeError, ValueError), match="JSON"):
            update()

    assert runtime.snapshot().registry == {}
    assert runtime.snapshot().route_graph == {}
