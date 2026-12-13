"""The loop recompiles after every action, then pays for the driver to do it again.

THE BRIEF FOR THIS ITEM SAID C11 AND C24 "recompile/scroll/probe until the budget
runs out, then reach for visual marking too late". MEASURED at this HEAD, 3x each,
claude-code driver, isolated HYDRA_ARCHIVE_DB per run, that premise is FALSE --
see the report. What the C24 traces DO show is a smaller, exact defect.

    C24 r1  FAIL  max_steps_reached at 22 of 22
      1 submit_form  2 click  3 click  4 recompile_page  5 navigate
      6 extract_content  7 recompile_page  8 navigate
      9 visual_mark 10 id_click 11 type 12 type 13 type
     14 visual_mark 15 id_click 16 visual_mark
     17 evaluate_js 18 recompile_page
     19 visual_mark 20 id_click
     21 evaluate_js 22 recompile_page          <- budget gone

    C24 r2  PASS  answered at 18 steps -- the SAME shape, four steps cheaper.

Steps 4, 18 and 22 are `recompile_page` issued immediately after a NAV-CLASS
action (click, evaluate_js). `_AGENT_LOOP_NAV_ACTIONS` contains exactly those
actions, and after every successful one of them the loop ALREADY awaits
`refresh_schemas(session_id, settle=True)` and then re-surfaces
`mounted["tools"]` from `_registry_seed_tools`. The tree the driver is asking to
rebuild was rebuilt, with a settle wait, before it was ever asked.

So those three steps could not return anything the driver did not already have.
They are 3 of 22 on a class that failed by fewer steps than that, and the passing
run of the same class spent 2 of them itself. This is not a heuristic about being
"stuck": the loop KNOWS it just recompiled, so the redundancy is certain, and the
guard's threshold is one.

Step 7 is the counter-example that keeps this honest: it follows
`extract_content`, which is NOT nav-class, so the loop did NOT recompile and that
recompile is legitimate work. It must still go through.

BOUNDED (consequence 3). A refusal costs a corrective turn, and the corrective
budget is what ends most off-board runs. This originally refused a capped number
of times per run and then let the call through; that cap was REMOVED after board
19 measured it releasing on C24 and spending four steps on rebuilds the loop had
already certified as useless. The bound is now the corrective-turn budget itself
(`_MAX_CORRECTIVE_DRIVER_TURNS` = 8, reset after any successful step), which is
the stricter and truer valve -- see
`test_it_never_stops_refusing_a_call_it_certified_as_useless`.
"""
from __future__ import annotations

import inspect

from hydra_aci.runtime.orchestrator import (
    _AGENT_LOOP_NAV_ACTIONS,
    HydraOrchestrator,
)


def _orch():
    return HydraOrchestrator.__new__(HydraOrchestrator)


def test_the_helper_exists():
    assert hasattr(HydraOrchestrator, "_recompile_would_be_redundant"), (
        "nothing tells a driver that the tree it is asking to rebuild was "
        "rebuilt after its last action -- C24 spent 3 of 22 steps on that"
    )


def test_a_recompile_right_after_the_loop_recompiled_is_redundant():
    """THE DEFECT: steps 18 and 22 of the measured C24 failure."""
    assert _orch()._recompile_would_be_redundant(
        "recompile_page", refreshed=True, refusals=0
    ) is True


def test_a_recompile_the_loop_did_not_do_is_legitimate():
    """Step 7 of the same trace: `extract_content` is not nav-class, so the loop
    did NOT refresh and the driver's recompile is real work."""
    assert _orch()._recompile_would_be_redundant(
        "recompile_page", refreshed=False, refusals=0
    ) is False


def test_only_recompile_is_ever_intercepted():
    """Every other action -- including the reads and the visual path -- is
    untouched. This guard makes no claim about being stuck."""
    for action in ("web_read", "extract_content", "semantic_extract", "visual_mark",
                   "scroll", "click", "id_click", "type", "navigate", "evaluate_js",
                   "static_data_query", "api_call", ""):
        assert _orch()._recompile_would_be_redundant(
            action, refreshed=True, refusals=0
        ) is False, action


def test_it_never_stops_refusing_a_call_it_certified_as_useless():
    """REPLACES `test_it_stops_refusing_after_its_cap`, which asserted that past
    the cap "the driver gets its recompile and the run behaves exactly as it does
    today". That cap was a valve against refusing FOREVER -- bounding the cost of
    a WRONG refusal -- not a claim that the fourth rebuild is useful.

    Two things settle it against the cap:

    1. A wrong refusal is not reachable. `refreshed` is raised by the loop only
       where its OWN `refresh_schemas` returned; a recompile that timed out or
       threw leaves the flag down and goes through (see the stale-menu test
       below). So the predicate is the certainty its docstring claims, not a
       heuristic that might misfire.
    2. The release is what actually cost a run. MEASURED on board 19, 29
       classes: 9 refusals -- 5 reached 1/3, 3 reached 2/3, exactly ONE
       exhausted the cap -- and that class was C24, whose trace then carries
       FOUR executed `recompile_page` steps inside the 22-step budget it failed
       by. C24 passes in 19 steps when it passes.

    Refusing forever stays BOUNDED (consequence 3) by a better valve that
    already exists: `_MAX_CORRECTIVE_DRIVER_TURNS` (8) ends the loop with
    `correction_budget_exhausted`, and the counter RESETS after any successful
    step -- so a driver that adapts keeps its whole step budget.

    This is a STRICTER guard than before, not a weakened one."""
    orch = _orch()
    for spent in (0, 1, 2, 3, 8, 99):
        assert orch._recompile_would_be_redundant(
            "recompile_page", refreshed=True, refusals=spent
        ) is True, spent


# --------------------------------------------------------------------------
# the premise the fix rests on: the loop really does recompile for the driver
# --------------------------------------------------------------------------


def test_the_actions_the_loop_recompiles_after_are_the_ones_c24_used():
    """click and evaluate_js -- the two the measured wasted steps followed."""
    assert "click" in _AGENT_LOOP_NAV_ACTIONS
    assert "id_click" in _AGENT_LOOP_NAV_ACTIONS
    assert "evaluate_js" in _AGENT_LOOP_NAV_ACTIONS
    assert "submit_form" in _AGENT_LOOP_NAV_ACTIONS
    assert "navigate" in _AGENT_LOOP_NAV_ACTIONS
    # NOT nav-class: the loop does not refresh after these, so a recompile
    # following one of them is legitimate (C24 step 7).
    assert "extract_content" not in _AGENT_LOOP_NAV_ACTIONS
    assert "scroll" not in _AGENT_LOOP_NAV_ACTIONS


def test_the_flag_is_raised_only_where_the_loop_actually_refreshed():
    """The signal must come from the loop's OWN refresh, not from guessing what a
    tool probably did -- a refresh that timed out or threw leaves the menu stale
    and the driver's recompile is then real work."""
    src = inspect.getsource(HydraOrchestrator._agent_loop)
    assert "tools_refreshed_since_last_step" in src
    refresh = src.find("refresh_schemas(session_id, settle=True)")
    assert refresh != -1
    raised = src.find("tools_refreshed_since_last_step = True")
    assert raised > refresh, (
        "the flag is raised before the refresh is known to have succeeded, so a "
        "timed-out recompile would be reported as done"
    )


def test_it_is_wired_into_the_loop():
    src = inspect.getsource(HydraOrchestrator._agent_loop)
    assert "_recompile_would_be_redundant" in src


def test_the_flag_is_cleared_once_a_step_runs():
    """It describes the gap between the loop's refresh and the driver's NEXT
    proposal. Left standing it would refuse a legitimate recompile later in the
    run."""
    src = inspect.getsource(HydraOrchestrator._agent_loop)
    assert "tools_refreshed_since_last_step = False" in src
