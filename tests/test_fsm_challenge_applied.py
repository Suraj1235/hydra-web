"""Tests for the Task 9 Wave 0 FSM challenge seam.

``LifecycleState.CHALLENGE`` has always been reachable in
``hydra_aci.runtime.fsm``'s transition graph, but nothing in production ever
applied ``LifecycleEvent.CHALLENGE`` against a live session -- H7's
``HitlRouter.detect_challenge``/``resolve_challenge`` ran without the FSM
ever recording a challenge state. ``RuntimeOrchestrator.enter_challenge``
(mirroring the Task 8 ``enter_probe`` seam) closes that gap.
"""

from __future__ import annotations

import importlib
from unittest.mock import AsyncMock

import pytest

from hydra_aci.runtime.fsm import LifecycleState
from hydra_aci.sdk import HydraSDK


def _structured_discovery():
    tool = {
        "name": "list_products",
        "description": "List products from the public catalog",
        "parameters": {"type": "object", "properties": {}, "required": []},
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://shop.example/api/products",
            "source_type": "openapi",
        },
    }
    return {"api_found": True, "fallback_tools": [tool]}


@pytest.mark.asyncio
async def test_enter_challenge_transitions_fsm_to_challenge():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    discovery = _structured_discovery()
    sdk._scout = AsyncMock(return_value=(discovery, None))

    try:
        mounted = await orchestrator.mount(
            "https://shop.example",
            goal="list products",
            probe="off",
        )
        session_id = mounted["session_id"]

        state = await orchestrator.enter_challenge(session_id)

        assert state is LifecycleState.CHALLENGE
        assert state.value == "challenge"
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()


@pytest.mark.asyncio
async def test_enter_challenge_can_transition_back_to_ready_and_resume_probing():
    """A challenge encountered mid-flow must be resumable, not a dead end."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    discovery = _structured_discovery()
    sdk._scout = AsyncMock(return_value=(discovery, None))

    try:
        mounted = await orchestrator.mount(
            "https://shop.example",
            goal="list products",
            probe="off",
        )
        session_id = mounted["session_id"]

        assert await orchestrator.enter_challenge(session_id) is LifecycleState.CHALLENGE
        assert await orchestrator.enter_probe(session_id) is LifecycleState.PROBING
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()


class _RecordingRuntime:
    """Minimal RuntimeStateMachine stand-in that records applied events."""

    def __init__(self) -> None:
        self.applied: list = []

    def apply(self, event):  # sync -> _run_maybe_async returns it as-is
        self.applied.append(event)
        return event


def test_probe_challenge_bridge_applies_challenge_event_in_production():
    """The probe loop's challenge bridge is the real production caller for
    ``LifecycleEvent.CHALLENGE`` -- on H7 detection it both records the event
    and drives the session FSM into the CHALLENGE state, not only in tests that
    call ``enter_challenge`` directly.
    """
    from hydra_aci.probe import _bridge_challenge_events
    from hydra_aci.runtime.fsm import LifecycleEvent

    class _DetectingRouter:
        def detect_challenge(self, page):
            return "recaptcha"

    runtime = _RecordingRuntime()
    session = {"runtime": runtime, "challenge_router": _DetectingRouter()}

    _bridge_challenge_events(session, page=object())

    assert LifecycleEvent.CHALLENGE in runtime.applied
    assert session["challenge_events"][0]["type"] == "recaptcha"
    assert session["challenge_events"][0]["status"] == "detected"


def test_probe_challenge_bridge_is_a_noop_when_no_challenge_is_detected():
    """No challenge -> no FSM event applied and no challenge event recorded."""
    from hydra_aci.probe import _bridge_challenge_events

    class _QuietRouter:
        def detect_challenge(self, page):
            return None

    runtime = _RecordingRuntime()
    session = {"runtime": runtime, "challenge_router": _QuietRouter()}

    _bridge_challenge_events(session, page=object())

    assert runtime.applied == []
    assert session.get("challenge_events", []) == []
