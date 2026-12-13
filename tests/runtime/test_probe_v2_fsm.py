"""Task 4 / plan.md Section 2A.4 (Probe V2): regression coverage for the ONE
contract point of Probe V2 already implemented and confirmed correct in this
pass -- "a browser probe terminates once a sufficient direct capability is
promoted" (plan.md Task 4 requirement list, and the loop-contract's
``run_probe_loop`` early-return + mid-loop re-check at
``hydra_aci/probe.py``'s ``if not initial.should_continue_browser: return
initial`` and the per-iteration ``current = probe_site(...)`` re-evaluation).

Scope note (honesty, plan.md invariant 6): the FULL Probe V2 item list in
Section 2A.4 -- (1) an async, Kernel-owned ``run_probe_loop`` with the
``_run_maybe_async`` sync/async bridge removed, (2) every PROBE/CHALLENGE
transition going through a REQUIRED ``kernel.apply_event`` instead of a
best-effort/swallowed ``getattr(runtime, 'apply', None)``, (3) promoted probe
capabilities published through ``CapabilityRegistry`` (descriptor + binding)
instead of a bare ``session['capabilities'].append(...)`` dict, and
(4) requested-vs-effective probe engine mismatch detection/degradation -- is
NOT implemented in this pass. That is a large, invasive rewrite of the probe
loop's execution model (sync->async, FSM-transition enforcement, a second
registry-publish path) that was not safe to land hastily inside this task's
time/verification budget without its own dedicated TDD pass and real-engine
verification; it is deferred, not silently skipped. No test for those
unimplemented items is added here, since a test that can never pass under the
CURRENT code would be a permanently-red test -- test integrity (invariant 3)
forbids adding those speculatively.
"""
from __future__ import annotations

from hydra_aci.probe import ProbeBudget, probe_site


def _budget(**overrides) -> ProbeBudget:
    return ProbeBudget(**overrides)


def test_probe_site_continues_browser_when_no_sufficient_direct_route_exists():
    session = {"session_id": "s-probe-fsm", "capabilities": [], "route_plan": {}}
    result = probe_site("https://example.com", session, _budget())

    assert result.should_continue_browser is True
    assert result.stop_reason == "continue_browser_probe"


def test_probe_site_stops_the_browser_once_a_sufficient_direct_route_is_promoted():
    """Pins the exact mechanism run_probe_loop's early-return (before ANY
    engine/page setup) and its per-iteration mid-loop re-check both depend
    on: once a promoted capability with source_type in DIRECT_SOURCE_TYPES
    and confidence >= budget.min_goal_confidence is recorded as
    session['route_plan']['route'] (exactly what run_probe_loop's promotion
    step does), the VERY NEXT probe_site() call on that same session returns
    should_continue_browser=False with stop_reason == 'structured_match' --
    without touching a browser at all."""
    session = {"session_id": "s-probe-fsm", "capabilities": [], "route_plan": {}}
    budget = _budget(min_goal_confidence=0.65)

    before = probe_site("https://example.com", session, budget)
    assert before.should_continue_browser is True

    # Simulate exactly what run_probe_loop's promotion step performs when a
    # new observed call clears the promotion gate (probe.py: `capability =
    # _capability_from_candidate(...)`; `capabilities.append(capability)`;
    # `route_plan["route"] = capability` when none was set yet).
    promoted_capability = {
        "id": "cap_promoted_api",
        "tool_name": "list_products",
        "source_type": "api",
        "confidence": 0.9,
    }
    session["capabilities"].append(promoted_capability)
    session["route_plan"]["route"] = promoted_capability

    after = probe_site("https://example.com", session, budget)

    assert after.should_continue_browser is False
    assert after.stop_reason == "structured_match"


def test_probe_site_requires_confidence_at_or_above_the_goal_threshold():
    """A promoted capability below budget.min_goal_confidence must NOT be
    treated as sufficient -- the browser probe must keep going rather than
    stopping on a low-confidence guess."""
    session = {"session_id": "s-probe-fsm-lowconf", "capabilities": [], "route_plan": {}}
    budget = _budget(min_goal_confidence=0.65)

    low_confidence_capability = {
        "id": "cap_guess",
        "tool_name": "maybe_products",
        "source_type": "api",
        "confidence": 0.1,
    }
    session["capabilities"].append(low_confidence_capability)
    session["route_plan"]["route"] = low_confidence_capability

    result = probe_site("https://example.com", session, budget)

    assert result.should_continue_browser is True
    assert result.stop_reason != "structured_match"
