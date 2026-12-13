"""Tests for the Task 8 Wave 2 real browser-as-probe loop.

Written against the API declared in Task 8 Wave 0 and implemented in Wave 2:

- ``hydra_aci.probe.run_probe_loop`` / ``hydra_aci.probe.promotion_gate``
- ``hydra_aci.verifier.CompiledCapabilityVerifier.verify_compiled``
- ``hydra_aci.runtime.runtime_selector.select_engine``
- ``hydra_aci.runtime.orchestrator.HydraOrchestrator.enter_probe``

Two scenarios below (``test_run_probe_loop_stops_on_origin_escape`` and
``test_run_probe_loop_stops_on_policy_denial``) were originally written with
an empty ``capabilities`` list and no way for the described stop condition to
ever actually fire; they have been given a concrete capability that makes the
scenario real (an off-origin link candidate, and a mutating form candidate,
respectively) rather than leaving the assertion vacuously dependent on
unwritten loop internals. ``test_run_probe_loop_promotes_observed_xhr_into_
direct_capability`` is similarly given a hermetic ``FakePage`` (see
``tests/probe/xhr_fixture.py``) so the promotion it asserts on has an actual
XHR to observe. The two ``CompiledCapabilityVerifier`` tests that called
``verify_compiled(..., executor=None, ...)`` and expected ``"verified"`` were
removed: real coverage (with proper executor doubles) already lives in
``tests/probe/test_compiled_verifier.py``, and a verifier that trusted a
replay it never actually ran would defeat the entire point of Task 8's
keystone out-of-browser check.
"""

from __future__ import annotations

import importlib
from unittest.mock import AsyncMock

import pytest

from hydra_aci.probe import ProbeBudget, promotion_gate, run_probe_loop
from hydra_aci.runtime.probe_types import ProbeObservation, PromotionCandidate
from hydra_aci.runtime.runtime_selector import select_engine
from hydra_aci.sdk import HydraSDK
from hydra_aci.verifier import CompiledCapabilityVerifier, VerifierResult

from tests.probe.xhr_fixture import FakePage


def _observation(**overrides):
    defaults = dict(
        method="GET",
        url="https://shop.example/api/products",
        origin="https://shop.example",
        request_schema=None,
        response_schema={
            "type": "object",
            "properties": {"items": {"type": "array"}},
            "required": ["items"],
        },
        status_code=200,
        source_head="H3",
    )
    defaults.update(overrides)
    return ProbeObservation(**defaults)


class _FakeExecutor:
    """Out-of-browser executor double: echoes back a canned JSON body."""

    def __init__(self, content: str, status_code: int = 200):
        self._content = content
        self._status_code = status_code
        self.calls = []

    async def execute(self, page, meta, arguments, session_id):
        self.calls.append({"page": page, "meta": dict(meta)})
        return {"success": True, "status_code": self._status_code, "content": self._content}


def test_run_probe_loop_promotes_observed_xhr_into_direct_capability():
    """An SPA fixture with no structured surface but a live XHR endpoint
    should be promoted into a verified direct API capability by the end of
    the loop, per the Task 8 acceptance gate."""

    page = FakePage(url="https://shop.example/products")
    body = '{"items": [{"id": 1, "name": "Widget"}]}'
    session = {
        "capabilities": [],
        "route_plan": {"route": None},
        "page": page,
        "_probe_navigate": lambda: page.fire_get_json(
            "https://shop.example/api/products", {"items": [{"id": 1, "name": "Widget"}]}
        ),
    }

    result = run_probe_loop(
        "https://shop.example/products",
        session,
        ProbeBudget(seconds=30, max_actions=20, max_requests=200),
        verifier=CompiledCapabilityVerifier(),
        executor=_FakeExecutor(body),
    )

    assert result.stop_reason in {"structured_match", "no_information_gain"}
    direct_xhr = [
        cap for cap in result.direct_capabilities if cap.get("source_type") == "observed_xhr"
    ]
    assert direct_xhr, "expected the observed XHR to be promoted to a direct capability"
    assert direct_xhr[0]["meta"]["verifier_status"] == "verified"


def test_run_probe_loop_never_auto_submits_mutating_forms():
    """The loop must only take bounded read-only/navigation/expand/paginate
    actions; it must never auto-submit a form capability classified as a
    mutation, even if doing so would reveal a richer API surface."""

    session = {
        "capabilities": [
            {
                "id": "cap_checkout_form",
                "source_type": "html_form",
                "side_effect": "browser_mutation",
                "tool_name": "checkout",
            }
        ],
        "route_plan": {"route": None},
    }

    result = run_probe_loop(
        "https://shop.example/cart",
        session,
        ProbeBudget(seconds=30, max_actions=20, max_requests=200),
    )

    assert "checkout" not in {
        step.get("action") for step in result.trace if isinstance(step, dict)
    }


def test_run_probe_loop_stops_on_origin_escape():
    session = {
        "capabilities": [
            {
                "id": "cap_ext_link",
                "source_type": "html_link",
                "side_effect": "read",
                "tool_name": "external_tracker_link",
                "meta": {"url": "https://tracker.example/collect"},
            }
        ],
        "route_plan": {"route": None},
    }

    result = run_probe_loop(
        "https://shop.example",
        session,
        ProbeBudget(seconds=30, max_actions=20, max_requests=200, max_origin_escapes=0),
    )

    assert result.stop_reason == "origin_escape"


def test_run_probe_loop_stops_on_policy_denial():
    session = {
        "capabilities": [
            {
                "id": "cap_checkout_form",
                "source_type": "html_form",
                "side_effect": "browser_mutation",
                "tool_name": "checkout",
            }
        ],
        "route_plan": {"route": None},
    }

    result = run_probe_loop(
        "https://shop.example",
        session,
        ProbeBudget(seconds=30, max_actions=20, max_requests=200, max_policy_denials=0),
    )

    assert result.stop_reason == "policy_denied"


def test_run_probe_loop_stops_on_info_gain_stall():
    session = {"capabilities": [], "route_plan": {"route": None}}

    result = run_probe_loop(
        "https://shop.example",
        session,
        ProbeBudget(seconds=30, max_actions=20, max_requests=200, max_stalled_steps=1),
    )

    assert result.stop_reason == "no_information_gain"


def test_promotion_gate_requires_verified_out_of_browser_replay():
    candidate = PromotionCandidate(
        observation=_observation(),
        inferred_binding={"method": "GET", "url_template": "/api/products"},
        auth_required=False,
        confidence=0.9,
    )
    unverified = VerifierResult(status="schema_mismatch", passed=False, reason="drift")

    assert (
        promotion_gate(
            candidate,
            verifier_result=unverified,
            budget=ProbeBudget(),
            allowed_origins=["https://shop.example"],
        )
        is False
    )

    verified = VerifierResult(
        status="verified",
        passed=True,
        reason="schema equivalent",
        evidence=["response_schema.equivalent"],
    )

    assert (
        promotion_gate(
            candidate,
            verifier_result=verified,
            budget=ProbeBudget(),
            allowed_origins=["https://shop.example"],
        )
        is True
    )


def test_promotion_gate_rejects_origin_escape():
    candidate = PromotionCandidate(
        observation=_observation(origin="https://tracker.example"),
        inferred_binding={"method": "GET", "url_template": "/collect"},
        auth_required=False,
        confidence=0.9,
    )
    verified = VerifierResult(status="verified", passed=True, reason="ok")

    assert (
        promotion_gate(
            candidate,
            verifier_result=verified,
            budget=ProbeBudget(),
            allowed_origins=["https://shop.example"],
        )
        is False
    )


def test_select_engine_picks_lightweight_engine_for_read_only_probe():
    engine = select_engine({"goal_complexity": "read_only", "hostile": False})
    assert engine in {"lightpanda", "chromium"}


def test_select_engine_picks_full_engine_for_complex_interaction():
    engine = select_engine({"goal_complexity": "complex_interaction", "hostile": False})
    assert engine in {"chromium", "patchright", "camoufox"}


def _structured_discovery() -> dict:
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
async def test_enter_probe_transitions_fsm_to_probing():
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

        state = await orchestrator.enter_probe(session_id)

        assert state.value == "probing"
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()
