"""A run must say WHICH budget ended it, not just that one did.

THE 100, item 3: "Make the three budgets commensurable and report all three.
Today a run that dies at 8 corrective turns reports `budget_exhausted`
indistinguishably from one that ran out of steps."

MEASURED, a reproducible case rather than a reading of the source. A driver
alternating a corrective turn with a FAILING call, `max_steps=40`:

    turns=18  executed steps=9  status=max_steps_reached  stop_reason=budget_exhausted

Nine of forty steps used, and the run reports that it ran out of steps. It did
not: each failed call recorded a `STRUCTURED_CALL_FAILED` fallback until the
FALLBACK budget was spent (orchestrator.py:7632), and that site sets the same
`budget_exhausted` flag the genuine step overrun sets (orchestrator.py:7843).
A second site does the same for a replayed mutation (orchestrator.py:6918).

⚠ WHY IT MATTERS MORE THAN A LABEL. A caller told "max_steps_reached" raises
max_steps and gets the identical thrash, because steps were never the limit.
This exact confusion is already on record in this project as having misled
analysis -- `budget_exhausted` was documented as meaning the CORRECTION-turn
budget, which is a third thing again.

⚠ THE BOUND THAT MUST NOT MOVE, and it is the trap this repo has paid for once.
`run_contract._map_legacy_status` maps anything it does not recognise to
**BLOCKED** -- deliberately, so an unknown terminal can never read as success.
A new status without a branch there would turn a recoverable partial run into
"Hydra refused this on policy grounds". The mapping is asserted below.
"""

from __future__ import annotations

import importlib

import pytest

from hydra_aci.runtime.run_contract import RunStatus, _map_legacy_status
from hydra_aci.sdk import HydraSDK

orch_mod = importlib.import_module("hydra_aci.runtime.orchestrator")

GOAL = "read the page and report the price"


def _mounted() -> dict:
    return {
        "session_id": "s1",
        "tools": [
            {
                "name": "direct_fetch_data",
                "description": "reads the page",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                },
                "meta": {"action": "static_data_query"},
            }
        ],
        "capabilities": [],
        "browser_launched": False,
    }


def _orch(*, succeeds: bool):
    orch = orch_mod.RuntimeOrchestrator(HydraSDK())

    async def call_tool(session_id, tool_name, arguments):
        if succeeds:
            return {
                "step": 1, "tool": tool_name, "status": "completed", "success": True,
                "output": {"data": "price is INR 909"},
            }
        return {
            "step": 1, "tool": tool_name, "status": "failed", "success": False,
            "error": "the upstream refused this call",
        }

    orch.call_tool = call_tool
    return orch


def _alternating(turns: dict, limit: int = 60):
    def policy(goal_, tools, history):
        turns["n"] += 1
        if turns["n"] > limit:
            return ("done", {"answer": "giving up"})
        if turns["n"] % 2 == 1:
            return ("no_such_tool_here", {})
        return ("direct_fetch_data", {"path": f"items.{turns['n']}.price"})

    return policy


@pytest.mark.asyncio
async def test_a_fallback_budget_stop_does_not_claim_it_ran_out_of_steps() -> None:
    """THE DEFECT: 9 of 40 steps used, reported as max_steps_reached."""
    turns = {"n": 0}
    result = await _orch(succeeds=False)._agent_loop(
        "s1", _mounted(), GOAL, 40, _alternating(turns)
    )

    assert result.get("steps", 0) < 40, "the fixture no longer stops early"
    assert result.get("status") != "max_steps_reached", result.get("status")


@pytest.mark.asyncio
async def test_the_stop_reason_names_the_fallback_budget() -> None:
    """A caller has to be able to branch on WHICH budget ran out."""
    turns = {"n": 0}
    result = await _orch(succeeds=False)._agent_loop(
        "s1", _mounted(), GOAL, 40, _alternating(turns)
    )

    assert "fallback" in str(result.get("stop_reason", "")), result.get("stop_reason")


@pytest.mark.asyncio
async def test_the_new_terminal_is_partial_and_recoverable_not_blocked() -> None:
    """THE BOUND. An unrecognised status maps to BLOCKED by design, which would
    report a recoverable partial run as a policy refusal."""
    turns = {"n": 0}
    result = await _orch(succeeds=False)._agent_loop(
        "s1", _mounted(), GOAL, 40, _alternating(turns)
    )

    status, recoverable, _token = _map_legacy_status(result)

    assert status is RunStatus.PARTIAL, (status, result.get("status"))
    assert recoverable is True


@pytest.mark.asyncio
async def test_a_real_step_exhaustion_still_says_so() -> None:
    """THE CONTROL. A run that genuinely spends its steps must be unchanged --
    otherwise this trades one mislabel for another."""
    turns = {"n": 0}

    def policy(goal_, tools, history):
        turns["n"] += 1
        return ("direct_fetch_data", {"path": f"items.{turns['n']}.price"})

    result = await _orch(succeeds=True)._agent_loop("s1", _mounted(), GOAL, 3, policy)

    assert result.get("status") == "max_steps_reached", result.get("status")
    assert result.get("stop_reason") == "budget_exhausted", result.get("stop_reason")


def test_the_known_terminals_stay_distinct() -> None:
    """The three budgets must not collapse back into one string."""
    assert _map_legacy_status({"status": "max_steps_reached"})[0] is RunStatus.PARTIAL
    assert _map_legacy_status({"status": "budget_exhausted"})[0] is not RunStatus.VERIFIED
    # And the fail-closed default is still there for anything genuinely unknown.
    assert _map_legacy_status({"status": "something_new"})[0] is RunStatus.BLOCKED


# --- the same lie at three more sites --------------------------------------


def test_no_budget_terminal_reads_as_a_policy_refusal() -> None:
    """⚠ FOUND BY RUNNING THE LIVE AXIS FOR THE FIX ABOVE.

    A real run on https://example.com/ came back:

        status=budget_exhausted stop=corrective_turn_budget_exhausted steps=7
        mapped=BLOCKED recoverable=False

    BLOCKED is the verdict a genuine POLICY REFUSAL produces -- an SSRF denial, a
    challenge waiting on a human. It tells a calling agent "do not retry, a human
    or a config change is needed". A run that merely spent its correction turns
    is none of those: it kept its progress and more room would help.

    THREE of the orchestrator's own terminals had no branch in
    `_map_legacy_status` and fell to its defensive default:

        budget_exhausted         (the CORRECTION-turn ceiling)
        wall_budget_exhausted    (its own comment: "a BOUNDED run that kept its
                                  partial progress")
        driver_made_no_progress  (the driver named non-existent tools)

    This is the same defect `ac32cf8` fixed for the mount watchdog -- a slow host
    reported as a refusal -- at three more sites, and reached from the other
    direction: there the PRODUCER lied, here the MAP does.
    """
    for status in ("budget_exhausted", "wall_budget_exhausted"):
        mapped, recoverable, _ = _map_legacy_status({"status": status})
        assert mapped is RunStatus.PARTIAL, (status, mapped)
        assert recoverable is True, status


def test_a_driver_that_never_acted_is_a_failure_not_a_refusal() -> None:
    """It executed nothing, so there is no partial progress to resume -- but it
    is a driver failure, not Hydra refusing on policy grounds."""
    mapped, _recoverable, _ = _map_legacy_status({"status": "driver_made_no_progress"})

    assert mapped is not RunStatus.BLOCKED
    assert mapped is RunStatus.FAILED


def test_the_fail_closed_default_is_untouched() -> None:
    """THE BOUND. The default exists so an UNKNOWN terminal can never read as
    success. Naming the known ones must not weaken it."""
    assert _map_legacy_status({"status": "something_new"})[0] is RunStatus.BLOCKED
    assert _map_legacy_status({})[0] is RunStatus.BLOCKED


def test_a_genuine_refusal_still_blocks() -> None:
    """The signal BLOCKED exists for."""
    mapped, recoverable, _ = _map_legacy_status({"status": "pending_human", "kind": "mfa"})

    assert mapped is RunStatus.NEEDS_AUTH and recoverable is True
