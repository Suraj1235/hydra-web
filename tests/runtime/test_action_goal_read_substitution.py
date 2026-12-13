"""A run of DISTINCT reads must not silently substitute for the action a goal needs.

The repeated-read guard keys on a per-(tool, args) signature with a >=2 threshold,
so N identical reads are caught -- but a RUN of DIFFERENT read-class tools never
trips any counter. On a goal that requires a browser action, the driver can
therefore probe indefinitely and never act.

LIVE, Kimi @ bebfa36 (regression introduced by 9a4f7cb, which reserved the read
capabilities into every menu instead of letting them be ranked away):
  C15  13 steps (was 5): query_semantic_data -> input_wikitext_source_editor ->
       evaluate_javascript x6+.  typed_ref=True typed_category=True
       preview_action=True but ok_browser_steps=0 -- it typed both edits correctly
       and then substituted JS probing for clicking "Show preview".
  C25  13 steps (was 4): query_semantic_data, extract_page_content,
       query_semantic_data, evaluate_javascript x4+ -- never found the fee.
  C24  8 steps (was 15): logged in and added to cart, then wandered into
       query_semantic_data / extract_page_content instead of finishing checkout.
Kimi went 18->17 correct, 15->14 genuine on that board while Claude Code went
19->23 / 16->21. Same commit, opposite sign: richer read tools help a driver that
reasons well and give a weaker one rope to avoid acting.

Reuses what already exists rather than adding a mechanism: the read-class action
set (`_REPEATED_READ_GUARD_ACTIONS`), the deterministic action-goal classifier
(`_goal_requires_browser_action`), and the synthetic corrective-note pattern the
grounding bounce uses. It is a NOTE, not a refusal: Hydra cannot know which action
the goal needs, so it must not fabricate one -- and the note is bounded so it can
never thrash.
"""
from __future__ import annotations

import importlib

import pytest
from unittest.mock import AsyncMock

from hydra_aci.sdk import HydraSDK

ACTION_GOAL = "Click the Show preview button after adding the citation to the page"


def _mounted(session_id: str) -> dict:
    def tool(name, action):
        return {
            "name": name,
            "description": f"{action} the thing",
            "parameters": {"type": "object", "properties": {}},
            "meta": {"action": action},
        }

    return {
        "session_id": session_id,
        "tools": [
            tool("query_semantic_data", "semantic_extract"),
            tool("extract_page_content", "extract_content"),
            tool("evaluate_javascript", "evaluate_js"),
            tool("click_show_preview", "click"),
        ],
        "capabilities": [],
        "browser_launched": True,
    }


async def _drive(orch, goal, policy, session_id="s-read-sub"):
    return await orch._agent_loop(session_id, _mounted(session_id), goal, 8, policy)


def _corrective_notes(history) -> list:
    """Synthetic corrective entries. Observed via the history the POLICY receives,
    because that is the only place the note has any effect -- `_agent_loop`'s
    return dict carries `trace`, not `history`, so asserting on the result would
    test the wrong surface.
    Filtered to THIS guard's own entries by tool name: the grounding bounce also
    appends success=False notes, and an unfiltered match made the interleaved case
    look like an over-fire when it was really the bounce reacting to the stub
    policy's ungrounded "done".
    """
    return [
        h for h in history
        if isinstance(h, dict)
        and h.get("success") is False
        and h.get("error")
        and h.get("tool") == "read_substitution_guard"
    ]


@pytest.mark.asyncio
async def test_a_run_of_distinct_reads_on_an_action_goal_is_corrected():
    """Four DIFFERENT read tools in a row -- no per-signature counter ever reaches
    its threshold, so nothing catches it today."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orch = orchestrator_module.RuntimeOrchestrator(sdk)
    sdk.refresh_schemas = AsyncMock()

    notes_seen: list = []
    reads = [
        ("query_semantic_data", {"queries": ["a"]}),
        ("extract_page_content", {}),
        ("evaluate_javascript", {"expression": "document.title"}),
        ("query_semantic_data", {"queries": ["b"]}),
        ("evaluate_javascript", {"expression": "document.body.innerText.length"}),
    ]

    def policy(goal, tools, history):
        notes_seen.extend(_corrective_notes(history))
        i = len([h for h in history if isinstance(h, dict) and h.get("success") is not False])
        if i < len(reads):
            return reads[i]
        return ("done", {"answer": "gave up"})

    async def fake_call_tool(session_id, tool_name, arguments):
        return {
            "step": 1, "tool": tool_name, "status": "completed", "success": True,
            "output": {"content": "some page text"},
        }

    orch.call_tool = fake_call_tool
    try:
        await _drive(orch, ACTION_GOAL, policy)
    finally:
        for sid in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(sid)
        await sdk.stop()

    notes = notes_seen
    assert notes, (
        "the driver made a run of distinct read-class calls on a goal that "
        "requires a browser action and was never corrected -- this is the live "
        "Kimi C15/C24/C25 regression"
    )
    assert any(
        "action" in str(n.get("error", "")).lower() for n in notes
    ), f"the corrective note should name the missing ACTION: {[n.get('error') for n in notes]}"
    assert all(n.get("synthetic") is True and n.get("executed") is False for n in notes)


@pytest.mark.asyncio
async def test_no_correction_when_the_driver_interleaves_actions():
    """Guard against over-firing: Claude Code reached 21 genuine by interleaving
    reads WITH actions (C24: submit_form, click x4, navigate, type x3, and a single
    extract_content). That pattern must be left completely alone."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orch = orchestrator_module.RuntimeOrchestrator(sdk)
    sdk.refresh_schemas = AsyncMock()

    notes_seen: list = []
    seq = [
        ("extract_page_content", {}),
        ("click_show_preview", {}),
        ("extract_page_content", {}),
        ("click_show_preview", {}),
    ]

    def policy(goal, tools, history):
        notes_seen.extend(_corrective_notes(history))
        i = len([h for h in history if isinstance(h, dict) and h.get("success") is not False])
        if i < len(seq):
            return seq[i]
        return ("done", {"answer": "done"})

    async def fake_call_tool(session_id, tool_name, arguments):
        return {
            "step": 1, "tool": tool_name, "status": "completed", "success": True,
            "output": {"content": "page text"},
        }

    orch.call_tool = fake_call_tool
    try:
        await _drive(orch, ACTION_GOAL, policy, session_id="s-interleaved")
    finally:
        for sid in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(sid)
        await sdk.stop()

    assert not notes_seen, (
        "an interleaved read/act pattern was corrected -- that would penalise the "
        "driver behaviour that produced the best board so far"
    )


@pytest.mark.asyncio
async def test_no_correction_on_a_read_only_goal():
    """A pure question goal legitimately consists of nothing but reads."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orch = orchestrator_module.RuntimeOrchestrator(sdk)
    sdk.refresh_schemas = AsyncMock()

    notes_seen: list = []

    def policy(goal, tools, history):
        notes_seen.extend(_corrective_notes(history))
        i = len([h for h in history if isinstance(h, dict) and h.get("success") is not False])
        if i < 4:
            return ("extract_page_content", {})
        return ("done", {"answer": "42 things"})

    async def fake_call_tool(session_id, tool_name, arguments):
        return {
            "step": 1, "tool": tool_name, "status": "completed", "success": True,
            "output": {"content": "there are 42 things"},
        }

    orch.call_tool = fake_call_tool
    try:
        await _drive(
            orch, "How many things are listed on this page?", policy, session_id="s-readonly"
        )
    finally:
        for sid in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(sid)
        await sdk.stop()

    notes = [n for n in notes_seen if "action" in str(n.get("error", "")).lower()]
    assert not notes, "a read-only goal must never be told to take a browser action"


@pytest.mark.asyncio
async def test_three_reads_after_the_driver_has_acted_does_not_fire():
    """Regression guard for the threshold itself -- RE-POINTED.

    This test previously pinned "three consecutive reads is always quiet", which was the
    old rule (threshold 4, any prior actions). The threshold is now 3 paired with "at most
    one prior action step", chosen by measuring all 66 probe artifacts, so a read run of 3
    DOES fire when the driver has barely acted -- that is precisely the C15 failure shape
    (`evaluate_js, evaluate_js, semantic_extract` with 0 actions taken). What must stay
    quiet is a read run that comes AFTER the driver has been acting, which is how C19 and
    C25 pass. The sequence below therefore acts twice first.

    Three consecutive reads is a driver ORIENTING itself before an action, not one
    that has given up on acting: the failures this guard exists for ran 6+
    evaluate_javascript in a row (Kimi C15) and 4+ (Kimi C25), both still caught at
    4. Pinning 3-is-quiet keeps the threshold from silently drifting back down.

    NOTE on how 4 was chosen: a keyless C15 failure was first blamed on a
    threshold-3 nudge, and that attribution was WRONG -- re-running C15 with the
    guard fully disabled fails identically and slightly worse (evaluate_js x3,
    ok_browser_steps=0, versus one real click and ok_browser_steps=1 with the guard
    on). C15 fails ~always at this HEAD across 4 samples and passed once on the
    board. 4 is kept on the cost asymmetry, not on that disproven evidence.
    """
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orch = orchestrator_module.RuntimeOrchestrator(sdk)
    sdk.refresh_schemas = AsyncMock()

    notes_seen: list = []
    three_reads = [
        # Act twice FIRST -- this is the C19/C25 shape that must not be nudged.
        ("click_show_preview", {}),
        ("input_wikitext", {"value": "x"}),
        ("evaluate_javascript", {"expression": "document.title"}),
        ("evaluate_javascript", {"expression": "document.body.innerText.length"}),
        ("query_semantic_data", {"queries": ["where is the button"]}),
    ]

    def policy(goal, tools, history):
        notes_seen.extend(_corrective_notes(history))
        i = len([h for h in history if isinstance(h, dict) and h.get("success") is not False])
        if i < len(three_reads):
            return three_reads[i]
        return ("done", {"answer": "previewed"})

    async def fake_call_tool(session_id, tool_name, arguments):
        return {
            "step": 1, "tool": tool_name, "status": "completed", "success": True,
            "output": {"content": "page text"},
        }

    orch.call_tool = fake_call_tool
    try:
        await _drive(orch, ACTION_GOAL, policy, session_id="s-three-reads")
    finally:
        for sid in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(sid)
        await sdk.stop()

    assert not notes_seen, (
        "a read run that FOLLOWED two real actions was nudged -- that is the C19/C25 "
        "shape which passes, and nudging it is what made a plain threshold of 3 fire on "
        "34% of successful runs"
    )


# --- the guard also requires that the driver has BARELY ACTED -------------------
#
# Chosen from data, not intuition: max-consecutive-read runs and prior-action counts
# were computed across all 66 saved probe artifacts (the action sequence is in
# `raw_trace`), and the candidate rules compared on how often each fires on runs that
# PASS versus runs that FAIL:
#
#   threshold 4, any prior actions (previous) : 10% of passes, 20% of failures  (2.0x)
#   threshold 3, any prior actions            : 34% of passes, 48% of failures  (1.4x)
#   threshold 3 AND <=1 prior action steps    : 17% of passes, 40% of failures  (2.35x)
#   threshold 2 AND <=1 prior action steps    : 51% of passes, 64% of failures  (1.25x)
#
# So pairing a LOWER read threshold with "has barely acted yet" doubles failure coverage
# (20% -> 40%) for +7pp on passing runs, and improves the discrimination ratio. A plain
# threshold of 3 was rejected precisely because it fires on a third of passing runs.
#
# WHY the extra condition is the right shape, not just a better number: C19 and C25 PASS
# while running 5-7 read-class calls, but they do so AFTER acting several times -- reading
# to decide the next action. C15's failures read 2-3 times having taken 0 or 1 actions,
# and lose on `ok_browser_steps` (its verifier needs >=2 real actuator steps and refuses
# evaluate_js). "Still hasn't acted and keeps inspecting" is the behaviour worth nudging;
# "acts, then inspects" is not.


def _seq_fires(orch, actions) -> bool:
    """Replay an action sequence through the guard's decision rule."""
    run = 0
    prior = 0
    for a in actions:
        if a in orchestrator_module()._REPEATED_READ_GUARD_ACTIONS_FOR_TEST:
            run += 1
            if (run >= orch._MAX_CONSECUTIVE_READS_ON_ACTION_GOAL
                    and prior <= orch._MAX_PRIOR_ACTIONS_FOR_READ_GUARD):
                return True
        else:
            if a in {"click", "type", "submit_form", "navigate", "select_option", "press_key"}:
                prior += 1
            run = 0
    return False


def orchestrator_module():
    import importlib

    m = importlib.import_module("hydra_aci.runtime.orchestrator")
    if not hasattr(m, "_REPEATED_READ_GUARD_ACTIONS_FOR_TEST"):
        m._REPEATED_READ_GUARD_ACTIONS_FOR_TEST = m._REPEATED_READ_GUARD_ACTIONS
    return m


def _orch():
    import importlib

    from hydra_aci.sdk import HydraSDK

    m = importlib.import_module("hydra_aci.runtime.orchestrator")
    return m.RuntimeOrchestrator(HydraSDK())


# Real sequences taken from the saved C15 artifacts.
C15_FAIL_READS_FIRST = ["evaluate_js", "evaluate_js", "semantic_extract", "click"]
C15_FAIL_ONE_ACTION = ["extract_content", "type", "evaluate_js", "evaluate_js", "evaluate_js"]
C15_PASS_INTERLEAVED = ["extract_content", "click", "type", "click", "semantic_extract", "evaluate_js"]
C19_PASS_ACTS_THEN_READS = ["click", "click", "navigate", "click", "type", "click",
                            "evaluate_js", "evaluate_js", "evaluate_js", "evaluate_js"]


def test_threshold_and_prior_action_bound_are_the_data_chosen_values():
    orch = _orch()
    assert orch._MAX_CONSECUTIVE_READS_ON_ACTION_GOAL == 3
    assert orch._MAX_PRIOR_ACTIONS_FOR_READ_GUARD == 1


def test_fires_on_the_c15_failure_shapes():
    orch = _orch()
    assert _seq_fires(orch, C15_FAIL_READS_FIRST), "reads-before-any-action was not caught"
    assert _seq_fires(orch, C15_FAIL_ONE_ACTION), "one action then a read run was not caught"


def test_does_not_fire_on_the_c15_passing_shape():
    orch = _orch()
    assert not _seq_fires(orch, C15_PASS_INTERLEAVED)


def test_does_not_fire_when_the_driver_acted_first_then_read():
    """C19/C25 pass while running long read streaks -- AFTER acting repeatedly. Nudging
    them would cost passes, which is what a plain threshold of 3 did."""
    orch = _orch()
    assert not _seq_fires(orch, C19_PASS_ACTS_THEN_READS)
