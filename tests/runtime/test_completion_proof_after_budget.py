"""Verifier-backed completion proven on the FINAL step must still count.

Board 10, C17a (KFF form): all five fields filled, 8 successful fill actions,
complete readback -- and `completed=False`. It used 14 of 16 steps and 234s of
560s, so nothing was actually exhausted except the step budget itself.

The loop is `while executed_tool_steps < max_steps`, and the completion check
(`interaction_goal_completion_proven`) runs INSIDE the body. When the final goal
clause is covered by the very last permitted step, the condition goes false and
the loop exits through its `else` -> budget_exhausted -> "max_steps_reached", so
nobody ever re-checks the proof that arrived on that last step.

Reporting a budget overrun when we hold verifier-backed proof of completion is
simply wrong. This re-checks ONCE after the loop using the SAME proof function --
it does not weaken anything: a run without that proof still reports the overrun.
"""
from __future__ import annotations

import importlib

import pytest

from hydra_aci.sdk import HydraSDK


def _orch(sdk):
    mod = importlib.import_module("hydra_aci.runtime.orchestrator")
    return mod.RuntimeOrchestrator(sdk)


GOAL = "fill in the form and click submit to send it"


def _covered_history():
    """History where BOTH goal clauses are covered and the last step verified."""
    return [
        {
            "tool": "fill_form", "action": "type", "args": {"value": "x"},
            "status": "success", "success": True,
            "result": {"details": "filled in the form"},
        },
        {
            "tool": "submit", "action": "click", "args": {"target": "submit"},
            "status": "success", "success": True,
            "verification": {"passed": True, "status": "passed"},
            "result": {"details": "clicked submit to send it"},
        },
    ]


def test_proof_function_accepts_the_covered_history():
    """Anchor: the fixture really does carry verifier-backed completion proof."""
    from hydra_aci.llm_policy import interaction_goal_completion_proven

    assert interaction_goal_completion_proven(GOAL, _covered_history()) is True


def test_proof_function_rejects_an_unfinished_history():
    from hydra_aci.llm_policy import interaction_goal_completion_proven

    unfinished = _covered_history()[:1]
    assert interaction_goal_completion_proven(GOAL, unfinished) is False


@pytest.mark.asyncio
async def test_budget_overrun_with_completion_proof_reports_completed():
    orch = _orch(HydraSDK())
    assert orch._completion_proven_at_budget_end(GOAL, _covered_history()) is True


@pytest.mark.asyncio
async def test_budget_overrun_without_proof_still_reports_the_overrun():
    """The guard must not turn every overrun into a success."""
    orch = _orch(HydraSDK())
    unfinished = _covered_history()[:1]
    assert orch._completion_proven_at_budget_end(GOAL, unfinished) is False


@pytest.mark.asyncio
async def test_a_single_clause_goal_is_not_promoted():
    """interaction_goal_completion_proven only speaks for MULTI-action goals."""
    orch = _orch(HydraSDK())
    assert orch._completion_proven_at_budget_end("read the page", _covered_history()) is False


@pytest.mark.asyncio
async def test_an_empty_history_is_never_promoted():
    orch = _orch(HydraSDK())
    assert orch._completion_proven_at_budget_end(GOAL, []) is False
