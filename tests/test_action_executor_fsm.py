from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.runtime.fsm import (
    LifecycleEvent,
    LifecycleState,
    RuntimeStateMachine,
)


class _Runtime:
    def __init__(self, state: LifecycleState) -> None:
        self.machine = RuntimeStateMachine(state)

    def snapshot(self) -> SimpleNamespace:
        return SimpleNamespace(state=self.machine.state)


class _Kernel:
    def __init__(self, runtime: _Runtime) -> None:
        self.sessions = {"session": {"runtime": runtime}}
        self.events: list[LifecycleEvent] = []

    async def apply_event(
        self,
        session_id: str,
        event: LifecycleEvent,
    ) -> LifecycleState:
        assert session_id == "session"
        self.events.append(event)
        return self.sessions[session_id]["runtime"].machine.apply(event)


def _executor(
    state: LifecycleState,
    *,
    resolved: bool,
) -> tuple[ActionExecutor, _Kernel]:
    runtime = _Runtime(state)
    kernel = _Kernel(runtime)
    router = SimpleNamespace(
        detect_challenge=AsyncMock(return_value="turnstile"),
        resolve_challenge=AsyncMock(return_value=resolved),
    )
    sdk = SimpleNamespace(router=router, kernel=kernel, config=SimpleNamespace())
    return ActionExecutor(sdk), kernel


@pytest.mark.asyncio
async def test_resolved_checkpoint_tracks_challenge_and_resumes_execution() -> None:
    executor, kernel = _executor(LifecycleState.EXECUTING, resolved=True)

    clear, error = await executor._run_h7_checkpoint(
        "pre_action",
        object(),
        "click",
        "session",
        None,
    )

    assert clear is True
    assert error is None
    assert kernel.events == [LifecycleEvent.CHALLENGE, LifecycleEvent.EXECUTE]
    assert kernel.sessions["session"]["runtime"].snapshot().state is LifecycleState.EXECUTING


@pytest.mark.asyncio
async def test_blocked_checkpoint_leaves_runtime_in_challenge_state() -> None:
    executor, kernel = _executor(LifecycleState.EXECUTING, resolved=False)

    clear, error = await executor._run_h7_checkpoint(
        "pre_action",
        object(),
        "click",
        "session",
        None,
    )

    assert clear is False
    assert "Challenge blocked action" in str(error)
    assert kernel.events == [LifecycleEvent.CHALLENGE]
    assert kernel.sessions["session"]["runtime"].snapshot().state is LifecycleState.CHALLENGE


@pytest.mark.asyncio
async def test_resolved_checkpoint_restores_verifying_state_formally() -> None:
    executor, kernel = _executor(LifecycleState.VERIFYING, resolved=True)

    clear, error = await executor._run_h7_checkpoint(
        "verification",
        object(),
        "click",
        "session",
        None,
    )

    assert clear is True
    assert error is None
    assert kernel.events == [
        LifecycleEvent.CHALLENGE,
        LifecycleEvent.READY,
        LifecycleEvent.EXECUTE,
        LifecycleEvent.VERIFY,
    ]
    assert kernel.sessions["session"]["runtime"].snapshot().state is LifecycleState.VERIFYING


@pytest.mark.asyncio
async def test_post_action_solution_is_not_resolved_until_challenge_clears() -> None:
    executor, kernel = _executor(LifecycleState.EXECUTING, resolved=True)
    executor.sdk.router.detect_challenge = AsyncMock(
        side_effect=["turnstile", "turnstile"]
    )

    clear, error = await executor._run_h7_checkpoint(
        "post_action",
        object(),
        "click",
        "session",
        None,
    )

    assert clear is False
    assert "remained after resolution" in str(error)
    assert kernel.events == [LifecycleEvent.CHALLENGE]
    assert kernel.sessions["session"]["runtime"].snapshot().state is LifecycleState.CHALLENGE


@pytest.mark.asyncio
async def test_post_action_solution_resumes_only_after_clear_verification() -> None:
    executor, kernel = _executor(LifecycleState.EXECUTING, resolved=True)
    executor.sdk.router.detect_challenge = AsyncMock(
        side_effect=["turnstile", None]
    )

    clear, error = await executor._run_h7_checkpoint(
        "post_action",
        object(),
        "click",
        "session",
        None,
    )

    assert clear is True
    assert error is None
    assert kernel.events == [LifecycleEvent.CHALLENGE, LifecycleEvent.EXECUTE]
