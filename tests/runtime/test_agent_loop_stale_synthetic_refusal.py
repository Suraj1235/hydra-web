"""A correct, grounded run must not be scored failed because of a STALE
synthetic refusal sitting in ``last_result``.

Root cause (orchestrator.py's ``_agent_loop`` -- re-verified at HEAD
4d5db69): three in-loop guards each assign a SYNTHETIC failed dict straight
to ``last_result`` and ``continue``:

  * the bad-tool-name refusal    (``tool_name not in allowed_tool_names``)
  * the mutation-replay refusal  (``_MUTATION_REPLAY_GUARD_EFFECTS`` +
    ``attempted_mutations``)
  * the repeated-read refusal    (``_REPEATED_READ_GUARD_ACTIONS`` +
    ``repeated_calls``)

Nothing reassigns ``last_result`` afterwards unless another tool actually
executes. If the driver's VERY NEXT turn complies -- literally what the
refusal text asks for ("reply done with the answer from what you already
have") -- and reaches a grounded ``done`` with no further tool call, the
loop breaks via the ``policy_completed = True`` path with ``last_result``
still pointing at that stale synthetic dict. ``last_step_failed`` reads it,
sees ``status="failed"``/``success=False``, and the whole run is reported
``status="failed"``, ``stop_reason="no_route"`` -- even though real,
grounded work was done and the policy legitimately finished.

Contrast the note-style guards in the same file (the grounding bounce, the
read-substitution note, the actuator-preference guard, the pre-loop
multi-source-read failure) which deliberately never touch ``last_result``
-- they are unaffected by this bug, and untouched by its fix.

The first three tests below reproduce the bug through each of the three
named guards INDEPENDENTLY -- this is the generality check: the fix must
live at the shared ``last_step_failed`` computation, not inside any one
guard, so all three independently-triggered scenarios are repaired by ONE
change with no per-guard special-casing.
``test_repeated_read_refusal_then_grounded_done_is_not_scored_failed`` is
the deliberately UNRELATED second scenario shape (a completely different
trigger condition -- read repetition, not mutation identity or name
validity) that the same fix must also handle.

These three are RED at HEAD and must turn GREEN after the fix.

``test_a_refusal_with_no_executed_tool_at_all_is_not_a_false_success``
pins the other half of the fix. Excluding the synthetic entry from
``last_step_failed`` is necessary but NOT sufficient: ``succeeded`` also
leaned on ``bool(history)`` as its proxy for "real work happened", and a
refusal populates history while executing nothing. So that exclusion
alone turns a do-nothing run (refuse once, then "done", ``steps == 0``)
into a reported success. ``succeeded`` must therefore be gated on the
run's own executed-step count. That test is RED with only the
``last_step_failed`` half applied, and GREEN with both.

The last two tests pin the contract the fix must NOT weaken: a REAL
executed failure -- whether it is the only thing that ran, or it runs
AFTER an earlier synthetic refusal -- must still be scored failed. The
exclusion must be keyed on the LAST result's OWN synthetic/executed
marking, never on "a synthetic entry appeared somewhere in this run".
These two are already GREEN at HEAD and must stay GREEN after the fix.
"""
from __future__ import annotations

import importlib
from unittest.mock import AsyncMock

import pytest

from hydra_aci.runtime.run_contract import RunStatus
from hydra_aci.sdk import HydraSDK


def _orchestrator():
    mod = importlib.import_module("hydra_aci.runtime.orchestrator")
    orch = mod.RuntimeOrchestrator(HydraSDK())
    orch.close = AsyncMock(return_value={"status": "closed"})
    orch._persist_session = AsyncMock()
    return orch


@pytest.mark.asyncio
async def test_mutation_replay_refusal_then_grounded_done_is_not_scored_failed():
    """Extends the pre-existing
    test_agent_loop_never_blind_retries_identical_mutation (same mounted /
    policy shape) with the assertion that test omits: the OUTER run
    outcome. Turn 1 deletes the item for real; turn 2 blind-retries the
    identical mutation and is refused; turn 3 complies with "done". The
    refusal was correct and the done is grounded -- the run must be
    reported succeeded, not failed.
    """
    orch = _orchestrator()
    orch.call_tool = AsyncMock(
        return_value={
            "status": "completed",
            "success": True,
            "tool": "delete_item",
            "verification": {"status": "unverified", "passed": None},
        }
    )

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] >= 3:
            return ("done", {})
        return ("delete_item", {"id": 1})  # identical mutating call twice

    mounted = {
        "session_id": "s-mutation",
        "tools": [
            {
                "name": "delete_item",
                "description": "delete an item",
                "parameters": {},
                "meta": {"side_effect": "mutating", "legacy_capability_id": "delete_item"},
            }
        ],
        "capabilities": [
            {"capability_id": "delete_item", "name": "delete_item", "side_effect": "mutating"}
        ],
        "route_plan": {},
    }

    try:
        result = await orch._agent_loop("s-mutation", mounted, "delete item 1", 6, fake_policy)
    finally:
        await orch.sdk.stop()

    orch.call_tool.assert_awaited_once()  # the mutation itself ran exactly once
    results = result["results"]
    assert results[0]["success"] is True
    refused = results[1]
    assert refused["success"] is False
    assert refused.get("synthetic") is True or refused.get("executed") is False

    assert result["status"] == "completed", (
        "a stale synthetic mutation-replay refusal poisoned the outcome of "
        f"a grounded done; got status={result['status']!r} "
        f"stop_reason={result.get('stop_reason')!r}"
    )
    assert result["stop_reason"] == "policy_reported_done_unverified"
    assert result["run_status"] == RunStatus.PARTIAL.value


@pytest.mark.asyncio
async def test_repeated_read_refusal_then_grounded_done_is_not_scored_failed():
    """GENERALITY CHECK -- an unrelated scenario shape (read repetition,
    not mutation identity): the same identical read succeeds twice, is
    refused on its 3rd attempt by the repeated-read guard, and the driver
    complies with "done" on the very next turn. Must be reported
    succeeded, not failed."""
    orch = _orchestrator()
    orch.call_tool = AsyncMock(
        return_value={
            "status": "completed",
            "success": True,
            "tool": "read_status",
            "verification": {"status": "unverified", "passed": None},
        }
    )

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] >= 4:
            return ("done", {})
        return ("read_status", {"path": "x"})  # identical read, 3 attempts

    mounted = {
        "session_id": "s-repeated-read",
        "tools": [
            {
                "name": "read_status",
                "description": "reads the status endpoint",
                "parameters": {},
                "meta": {"action": "static_data_query"},
            }
        ],
        "capabilities": [],
        "route_plan": {},
    }

    try:
        result = await orch._agent_loop(
            "s-repeated-read", mounted, "poll the health endpoint", 6, fake_policy
        )
    finally:
        await orch.sdk.stop()

    assert calls["n"] == 4
    assert orch.call_tool.await_count == 2  # 3rd identical read refused, never called
    results = result["results"]
    assert len(results) == 3
    assert results[0]["success"] is True and results[1]["success"] is True
    refused = results[2]
    assert refused["success"] is False
    assert refused.get("synthetic") is True or refused.get("executed") is False

    assert result["status"] == "completed", (
        "a stale synthetic repeated-read refusal poisoned the outcome of "
        f"a grounded done; got status={result['status']!r} "
        f"stop_reason={result.get('stop_reason')!r}"
    )
    assert result["stop_reason"] == "policy_reported_done_unverified"
    assert result["run_status"] == RunStatus.PARTIAL.value


@pytest.mark.asyncio
async def test_bad_tool_name_refusal_then_grounded_done_is_not_scored_failed():
    """Third guard, third independent reproduction: a real call succeeds,
    the driver then names a tool that was never mounted (refused before
    call_tool by the prompt-isolation allowlist check), and complies with
    "done" on the very next turn."""
    orch = _orchestrator()
    orch.call_tool = AsyncMock(
        return_value={
            "status": "completed",
            "success": True,
            "tool": "valid_tool",
            "verification": {"status": "unverified", "passed": None},
        }
    )

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("valid_tool", {"x": 1})
        if calls["n"] == 2:
            return ("no_such_tool_at_all", {})  # never mounted -> refused
        return ("done", {})

    mounted = {
        "session_id": "s-bad-tool-name",
        "tools": [
            {"name": "valid_tool", "description": "does a real thing", "parameters": {}}
        ],
        "capabilities": [],
        "route_plan": {},
    }

    try:
        result = await orch._agent_loop(
            "s-bad-tool-name", mounted, "process the queued job", 6, fake_policy
        )
    finally:
        await orch.sdk.stop()

    orch.call_tool.assert_awaited_once()
    results = result["results"]
    assert results[0]["success"] is True
    refused = results[1]
    assert refused["success"] is False
    assert refused.get("synthetic") is True or refused.get("executed") is False

    assert result["status"] == "completed", (
        "a stale synthetic bad-tool-name refusal poisoned the outcome of "
        f"a grounded done; got status={result['status']!r} "
        f"stop_reason={result.get('stop_reason')!r}"
    )
    assert result["stop_reason"] == "policy_reported_done_unverified"
    assert result["run_status"] == RunStatus.PARTIAL.value


@pytest.mark.asyncio
async def test_a_refusal_with_no_executed_tool_at_all_is_not_a_false_success():
    """The fix must not buy the three tests above at the price of a FALSE
    SUCCESS. A driver that names a non-existent tool ONCE (refused,
    synthetic, nothing dispatched) and then immediately says "done" has a
    NON-EMPTY history (the refusal is in it) but has executed ZERO tools.

    ``no_tools`` is ``policy_completed and not history``, so it is False
    here -- the refusal populates history. And ``succeeded`` used to lean
    on ``bool(history)`` as its proxy for "real work happened", which that
    same refusal satisfies. So naively excluding the synthetic entry from
    ``last_step_failed`` alone flips this run to
    ``status="completed"``/``run_status="partial"`` with ``steps == 0`` --
    a run that did nothing at all reported as a success.

    Empirically confirmed against this tree: with only the
    ``last_step_failed`` exclusion applied, this exact scenario returned
    ``status='completed'``, ``stop_reason='policy_reported_done_unverified'``,
    ``steps=0``, ``call_tool`` awaited 0 times. Gating ``succeeded`` on the
    run's own executed-step count restores ``failed``/``no_route`` -- the
    behaviour this scenario had BEFORE the fix, which was already correct
    and must be preserved."""
    orch = _orchestrator()
    orch.call_tool = AsyncMock(
        return_value={"status": "completed", "success": True, "tool": "valid_tool"}
    )

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("no_such_tool_at_all", {})  # refused; call_tool never reached
        return ("done", {})

    mounted = {
        "session_id": "s-refusal-only",
        "tools": [
            {"name": "valid_tool", "description": "never chosen", "parameters": {}}
        ],
        "capabilities": [],
        "route_plan": {},
    }

    try:
        result = await orch._agent_loop(
            "s-refusal-only", mounted, "do the thing", 6, fake_policy
        )
    finally:
        await orch.sdk.stop()

    orch.call_tool.assert_not_awaited()  # nothing was ever dispatched
    assert result["steps"] == 0
    assert len(result["results"]) == 1  # the refusal, and nothing else
    assert result["results"][0].get("synthetic") is True

    assert result["status"] == "failed", (
        "a run that executed ZERO tools must never be reported completed "
        f"just because its only history entry was excluded; got "
        f"status={result['status']!r} stop_reason={result.get('stop_reason')!r} "
        f"steps={result['steps']!r}"
    )
    assert result["stop_reason"] == "no_route"
    assert result["run_status"] == RunStatus.FAILED.value


@pytest.mark.asyncio
async def test_a_real_executed_failure_alone_is_still_scored_failed():
    """Contract that must NOT weaken: a policy that says "done" right
    after the last tool call errored out for REAL (unregistered tool /
    call_tool raised) must still be scored failed. Self-contained
    restatement of tests/runtime/test_orchestrator_execute.py::
    test_agent_loop_does_not_report_success_when_last_step_hard_failed --
    already GREEN at HEAD; must stay GREEN after the fix."""
    orch = _orchestrator()
    orch.call_tool = AsyncMock(side_effect=KeyError("nope"))

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("missing_tool", {})
        return ("done", {})

    mounted = {
        "session_id": "s-real-failure",
        "tools": [
            {"name": "missing_tool", "description": "will KeyError", "parameters": {}}
        ],
        "capabilities": [],
        "route_plan": {},
    }

    try:
        result = await orch._agent_loop(
            "s-real-failure", mounted, "do something", 5, fake_policy
        )
    finally:
        await orch.sdk.stop()

    assert result["status"] == "failed"
    assert result["stop_reason"] == "no_route"
    assert result["run_status"] == RunStatus.FAILED.value


@pytest.mark.asyncio
async def test_a_real_failure_after_an_earlier_synthetic_refusal_still_fails():
    """The exclusion must be keyed on the LAST result's own marking, not on
    "history contains a synthetic entry somewhere": a bad-tool-name
    refusal fires first (synthetic), then a DIFFERENT, real, mounted tool
    is tried and genuinely errors, then the policy says done. The REAL
    failure is the last thing that happened -- the run must still be
    scored failed. Already GREEN at HEAD; must stay GREEN after the fix."""
    orch = _orchestrator()
    orch.call_tool = AsyncMock(side_effect=KeyError("boom"))

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("no_such_tool_at_all", {})  # refused, synthetic, no call_tool
        if calls["n"] == 2:
            return ("flaky_tool", {})  # mounted, real call_tool invocation -> KeyError
        return ("done", {})

    mounted = {
        "session_id": "s-real-after-synthetic",
        "tools": [
            {"name": "flaky_tool", "description": "will KeyError", "parameters": {}}
        ],
        "capabilities": [],
        "route_plan": {},
    }

    try:
        result = await orch._agent_loop(
            "s-real-after-synthetic", mounted, "run the scheduled task", 6, fake_policy
        )
    finally:
        await orch.sdk.stop()

    orch.call_tool.assert_awaited_once()  # only the real tool was ever dispatched
    results = result["results"]
    assert len(results) == 2
    assert results[0].get("synthetic") is True or results[0].get("executed") is False
    assert results[1]["success"] is False
    assert results[1].get("synthetic") is not True and results[1].get("executed") is not False

    assert result["status"] == "failed", (
        "a REAL failure that happened to follow an earlier synthetic "
        "refusal must still fail the run"
    )
    assert result["stop_reason"] == "no_route"
    assert result["run_status"] == RunStatus.FAILED.value
