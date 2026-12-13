import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest

from hydra_aci.kernel import OrchestrationKernel, SessionState
from hydra_aci.runtime.fsm import LifecycleEvent, LifecycleState


@pytest.mark.asyncio
async def test_kernel_session_uses_runtime_as_its_only_state_authority():
    enclave = AsyncMock()
    with patch("hydra_aci.kernel.BrowserEnclave", return_value=enclave):
        kernel = OrchestrationKernel()
        session = await kernel.create_session("runtime-owned", "https://example.com", "inspect")

    runtime = session["runtime"]
    assert runtime.snapshot().state is LifecycleState.CREATED
    assert session["state"] is SessionState.INIT

    await kernel.transition_state("runtime-owned", SessionState.DISCOVERING)
    assert runtime.snapshot().state is LifecycleState.DISCOVERING
    assert session["state"] is SessionState.DISCOVERING

    await kernel.transition_state("runtime-owned", SessionState.TEARDOWN)
    assert runtime.snapshot().state is LifecycleState.CLOSED
    assert session["state"] is SessionState.TEARDOWN


@pytest.mark.asyncio
async def test_kernel_delete_closes_runtime_and_enclave_once():
    enclave = AsyncMock()
    with patch("hydra_aci.kernel.BrowserEnclave", return_value=enclave):
        kernel = OrchestrationKernel()
        session = await kernel.create_session("close-owned", "https://example.com", "inspect")

    runtime = session["runtime"]
    assert await kernel.delete_session("close-owned") is True
    assert runtime.snapshot().state is LifecycleState.CLOSED
    enclave.close.assert_awaited_once()
    assert "close-owned" not in kernel.sessions


@pytest.mark.asyncio
async def test_kernel_cleanup_events_cannot_bypass_runtime_close():
    enclave = AsyncMock()
    with patch("hydra_aci.kernel.BrowserEnclave", return_value=enclave):
        kernel = OrchestrationKernel()
        await kernel.create_session("no-bypass", "https://example.com", "inspect")

    with pytest.raises(ValueError, match="internal|close"):
        await kernel.apply_event("no-bypass", LifecycleEvent.CLOSE)

    assert enclave.close.await_count == 0
    await kernel.transition_state("no-bypass", SessionState.TEARDOWN)
    assert enclave.close.await_count == 1
    assert kernel.sessions["no-bypass"]["runtime"].snapshot().state is LifecycleState.CLOSED


@pytest.mark.asyncio
async def test_delete_detaches_under_lock_then_closes_outside_lock():
    close_started = asyncio.Event()
    close_gate = asyncio.Event()

    async def close():
        close_started.set()
        await close_gate.wait()

    enclave = AsyncMock()
    enclave.close.side_effect = close
    with patch("hydra_aci.kernel.BrowserEnclave", return_value=enclave):
        kernel = OrchestrationKernel(cleanup_timeout=1)
        await kernel.create_session("detached", "https://example.com", "inspect")

    deleting = asyncio.create_task(kernel.delete_session("detached"))
    await close_started.wait()
    acquired = False
    try:
        await asyncio.wait_for(kernel._lock.acquire(), timeout=0.05)
        acquired = True
    finally:
        if acquired:
            kernel._lock.release()
        close_gate.set()
        assert await deleting is True

    assert "detached" not in kernel.sessions


@pytest.mark.asyncio
async def test_kernel_inspection_dto_and_session_list_are_redaction_safe():
    enclave = AsyncMock()
    with patch("hydra_aci.kernel.BrowserEnclave", return_value=enclave):
        kernel = OrchestrationKernel()
        await kernel.create_session(
            "inspect-safe",
            "https://user:password@example.com/path?token=query-secret#fragment",
            "use password=goal-secret",
        )

    inspection = await kernel.inspect_session("inspect-safe")
    assert type(inspection).__name__ == "KernelSessionInspection"
    wire = json.dumps(inspection.to_dict())
    assert inspection.target == "https://example.com/path"
    assert "query-secret" not in wire
    assert "goal-secret" not in wire
    assert "runtime" not in wire
    assert "enclave" not in wire

    listed = await kernel.execute_rpc_method("session.list", {})
    listed_wire = json.dumps(listed)
    assert listed == {"sessions": [inspection.to_dict()]}
    assert "query-secret" not in listed_wire
    assert "goal-secret" not in listed_wire
    await kernel.delete_session("inspect-safe")
