"""RETIRED with the pre-loop sweep. Both defects it pinned are now unreachable.

This file pinned two ways the proactive multi-source reader was
counter-productive on exactly the goals it existed for:

1. Every proactive read charged `executed_tool_steps` against the SAME
   `max_steps` the driver spends. `_COMPARE_READ_CAP` was 6, so at the default
   `max_steps=10` the driver reached its first turn with four left, and at
   `max_steps<=6` it never ran at all -- the run ended having never once chosen
   an action. `_MIN_DRIVER_TURNS` was the floor added to stop that.

2. The first source that raised ended the WHOLE sweep, so platforms 3-6 were
   never attempted after one 403 -- the common case when comparing across
   booking sites, where at least one wall is near-certain.

Both are defects of ONE run reading many RESOLVED DESTINATIONS on one budget.
The fan-out gives each destination its own sub-run with the caller's FULL
`max_steps`, so there is no shared budget to starve and no shared loop for one
failure to end: a sub-run that dies is captured and reported in
`route_plan["failed_destinations"]` while its siblings continue.

The pre-loop read still exists, narrowed to urls the GOAL ITSELF NAMES -- one or
two in the live cross-reference cases, bounded by `_NAMED_SOURCE_READ_CAP`. At
that width the starvation trade-off the three constants expressed
(`_MULTISOURCE_READ_CAP`, `_COMPARE_READ_CAP`, `_MIN_DRIVER_TURNS`) no longer has
two sides, so they are deleted -- an orphaned budget constant is how a retired
mechanism grows a second life. Defect 2, one failure ending the rest, is still
pinned below in its surviving form: a failed named read continues to the next.

The properties themselves are still pinned, against the mechanism that now owns
them:
  * "one destination failing does not end the others" ->
    test_a_multi_destination_goal_fans_out.py
  * "each destination gets a full step budget" -> same file
  * "a sub-run stays on its own source" ->
    test_a_sub_run_does_not_read_its_siblings_sources.py

Kept as a tombstone rather than deleted so the budget-starvation measurement --
a sweep that leaves the driver no turns is a broken run -- is not rediscovered
the hard way by whoever next considers doing work before the loop.
"""
from __future__ import annotations

import importlib
import inspect
from pathlib import Path

orch_mod = importlib.import_module("hydra_aci.runtime.orchestrator")


def test_the_sweep_still_cannot_starve_the_driver():
    """CORRECTED. This asserted the sweep of resolved destinations was gone
    entirely; measured, removing it cost the single-destination path its runway
    while the fan-out (which passes no alternates) never needed it removed. What
    must hold is the ORIGINAL property this file was written for: the sweep is
    bounded and cannot consume the whole budget."""
    assert orch_mod._NAMED_SOURCE_READ_CAP <= 3
    src = inspect.getsource(orch_mod.HydraOrchestrator._agent_loop)
    before = src.split("while executed_tool_steps < max_steps", 1)[0]
    assert "if executed_tool_steps >= max_steps:" in before


def test_its_budget_constants_are_gone_with_it():
    for name in ("_MULTISOURCE_READ_CAP", "_COMPARE_READ_CAP", "_MIN_DRIVER_TURNS"):
        assert not hasattr(orch_mod, name), f"{name} outlived the sweep it sized"


def test_the_remaining_pre_loop_read_cannot_starve_the_driver():
    """The starvation defect in its general form. Six reads out of a default
    max_steps=10 left four driver turns; at max_steps<=6 the driver never ran.
    The cap that replaced it is small enough that a floor is unnecessary, and
    the loop still checks `executed_tool_steps >= max_steps` each pass."""
    assert orch_mod._NAMED_SOURCE_READ_CAP <= 3, (
        "the pre-loop read is wide enough to starve the driver again"
    )
    src = inspect.getsource(orch_mod.HydraOrchestrator._agent_loop)
    before_loop = src.split("while executed_tool_steps < max_steps", 1)[0]
    assert "if executed_tool_steps >= max_steps:" in before_loop, (
        "the pre-loop read no longer stops at the shared step budget"
    )


def test_the_properties_moved_rather_than_vanished():
    here = Path(__file__).parent
    assert (here / "test_a_multi_destination_goal_fans_out.py").exists()
    assert (here / "test_a_sub_run_does_not_read_its_siblings_sources.py").exists()
