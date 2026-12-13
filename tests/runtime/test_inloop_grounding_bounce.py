"""WS3: in-loop completion validator (grounding bounce).

Before accepting a policy "done", the agent loop checks the answer is grounded
in retrieved evidence (or, for a value-seeking goal, non-empty). If not -- and
bounces remain -- it appends a synthetic corrective note and re-loops so the
model can go fetch real evidence, instead of ending on a fabricated/empty answer
(the F-01 class). The post-loop grounding backstop still applies, so a
budget-exhausted bounce can never stamp an ungrounded answer.

Self-contained harness (mirrors tests/runtime/test_goal_loop.py) so it does not
depend on that module being importable as a package.
"""
from __future__ import annotations

import importlib
import json
from unittest.mock import AsyncMock

import pytest

from hydra_aci.runtime.orchestrator import (
    _enumerated_subgoal_count,
    _grounding_bounce_reason,
)
from hydra_aci.sdk import HydraSDK


# --- Enumerated-subgoal detection (pure) ----------------------------------


@pytest.mark.parametrize(
    "goal,expected",
    [
        # The live C19 goal: an explicit (1)..(11) run.
        ("On books.toscrape.com: (1) open the Travel category, (2) note the "
         "cheapest book, (3) go back to the home page, (4) open the Mystery "
         "category, (5) record its UPC", 5),
        # A stray parenthesised number in prose is NOT a step list.
        ("What did Array.prototype.flatMap() return in ES2019 (3) items?", 0),
        # Fewer than 3 markers: not worth gating.
        ("(1) log in (2) check out", 0),
        # Non-contiguous / not starting at 1: not a step list.
        ("see figure (2) and table (4) and note (7) as well", 0),
        ("", 0),
    ],
)
def test_enumerated_subgoal_count(goal, expected):
    assert _enumerated_subgoal_count(goal) == expected


# --- Under-coverage bounce ------------------------------------------------


def _ok_step(tool="read_web_page", content="Travel: 1000 Places  UPC: abc123"):
    return {"tool": tool, "status": "completed", "success": True,
            "output": {"content": content}}


def test_bounce_rejects_done_that_skipped_most_enumerated_steps():
    """Live C19 regression: an 11-part enumerated goal was answered after 5 tool
    steps with a page fragment. The answer was GROUNDED (real retrieved text), so
    the grounding check passed it -- nothing checked whether the goal's numbered
    steps had actually been carried out. Only the soft doctrine line said "do not
    stop early", and the model ignored it."""
    goal = ("(1) open Travel, (2) note the cheapest book, (3) go home, "
            "(4) open Mystery, (5) record its UPC, (6) open Poetry, "
            "(7) count the books")
    history = [_ok_step(), _ok_step()]
    reason = _grounding_bounce_reason(goal, "UPC: abc123", history)
    assert reason is not None, "a done that skipped most numbered steps must bounce"
    assert "7" in reason and "numbered" in reason.lower()


def test_no_bounce_once_enough_steps_for_each_enumerated_part():
    """Coverage satisfied -> accept. Guards against nagging a run that did the work."""
    goal = ("(1) open Travel, (2) note the cheapest book, (3) go home, "
            "(4) open Mystery, (5) record its UPC")
    history = [_ok_step() for _ in range(5)]
    assert _grounding_bounce_reason(goal, "UPC: abc123", history) is None


def test_no_coverage_bounce_on_a_plain_single_part_goal():
    """A normal read goal has no numbered list -- the coverage gate must never
    fire on it (that would bounce every ordinary one-step read)."""
    history = [_ok_step(content="Download Python 3.14.6, the latest stable release")]
    assert _grounding_bounce_reason(
        "what is the latest stable Python version", "3.14.6", history) is None



def _make_orchestrator(sdk):
    mod = importlib.import_module("hydra_aci.runtime.orchestrator")
    orch = mod.RuntimeOrchestrator(sdk)
    orch.close = AsyncMock(return_value={"status": "closed"})
    return orch


def _step(*, tool, action="static_data_query", verified=True, output=None):
    result = {
        "status": "completed",
        "success": True,
        "tool": tool,
        "tool_name": tool,
        "trace": [{"action": action, "tool": tool}] if action else [],
        "output": output if output is not None else {"content": f"{tool} result"},
    }
    if verified is not None:
        result["verification"] = {"status": "passed" if verified else "unverified", "passed": verified}
    return result


async def _run(orchestrator, session_id, mounted, goal, fake_policy, max_steps=6):
    return await orchestrator._agent_loop(session_id, mounted, goal, max_steps, fake_policy)


def _mounted(session_id):
    # Empty route_plan + a goal with no named URL so the turn-1 forced-read-only
    # primary and the multi-source gates decline and the done reaches the bounce.
    return {
        "session_id": session_id,
        "browser_launched": False,
        "tools": [
            {"name": "direct_fetch_data", "description": "read this page",
             "parameters": {}, "meta": {"action": "static_data_query"}},
        ],
        "capabilities": [],
        "route_plan": {},
    }


@pytest.mark.asyncio
async def test_bounce_rejects_ungrounded_done_answer():
    sdk = HydraSDK()
    orch = _make_orchestrator(sdk)
    orch.sdk.refresh_schemas = AsyncMock()
    executed: list[tuple[str, dict]] = []

    async def fake_call_tool(session_id, tool_name, arguments):
        executed.append((tool_name, dict(arguments or {})))
        return _step(tool=tool_name, output={"content": "The listed price is $42.50 in stock"})

    orch.call_tool = fake_call_tool
    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("done", {"answer": "The price is $999.00"})   # ungrounded -> bounce
        if calls["n"] == 2:
            return ("direct_fetch_data", {"query": "price"})       # fetch real evidence
        return ("done", {"answer": "The price is $42.50"})         # grounded -> accept

    result = await _run(orch, "s-b1", _mounted("s-b1"), "what is the price?", fake_policy)

    assert calls["n"] >= 3, "ungrounded done was not bounced (loop did not re-prompt)"
    assert any(t == "direct_fetch_data" for t, _ in executed), "loop did not continue to fetch"
    blob = json.dumps(result)
    assert "999" not in blob, "ungrounded $999 answer was accepted/stamped"


@pytest.mark.asyncio
async def test_bounce_budget_caps_at_two_then_accepts():
    sdk = HydraSDK()
    orch = _make_orchestrator(sdk)
    orch.sdk.refresh_schemas = AsyncMock()
    orch.call_tool = AsyncMock()  # never called: policy only ever says done
    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        return ("done", {"answer": "The price is $999.00"})  # always ungrounded

    result = await _run(orch, "s-b2", _mounted("s-b2"), "what is the price?", fake_policy, max_steps=6)

    # 2 bounces (the budget), then the 3rd ungrounded done is accepted.
    assert calls["n"] == 3, f"expected 2 bounces then accept, got {calls['n']} policy calls"
    # Post-loop grounding backstop: an ungrounded answer can never be stamped.
    assert "999" not in json.dumps(result), "budget-exhausted bounce stamped the ungrounded answer"


@pytest.mark.asyncio
async def test_bounce_fires_on_empty_answer_value_goal():
    sdk = HydraSDK()
    orch = _make_orchestrator(sdk)
    orch.sdk.refresh_schemas = AsyncMock()
    executed: list[tuple[str, dict]] = []

    async def fake_call_tool(session_id, tool_name, arguments):
        executed.append((tool_name, dict(arguments or {})))
        return _step(tool=tool_name, output={"content": "There are 42 episodes total"})

    orch.call_tool = fake_call_tool
    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("done", {})  # empty answer on a value-seeking goal -> bounce
        return ("direct_fetch_data", {"query": "episodes"})

    await _run(orch, "s-b3", _mounted("s-b3"), "how many episodes are there?", fake_policy)

    assert calls["n"] >= 2, "empty-answer done on a value goal was not bounced"
    assert any(t == "direct_fetch_data" for t, _ in executed)


@pytest.mark.asyncio
async def test_no_bounce_on_grounded_answer():
    sdk = HydraSDK()
    orch = _make_orchestrator(sdk)
    orch.sdk.refresh_schemas = AsyncMock()

    async def fake_call_tool(session_id, tool_name, arguments):
        return _step(tool=tool_name, output={"content": "current release is version 3.13.6"})

    orch.call_tool = fake_call_tool
    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("direct_fetch_data", {"query": "version"})
        return ("done", {"answer": "3.13.6"})   # grounded (3.13.6 is in the evidence)

    result = await _run(orch, "s-b4", _mounted("s-b4"), "what is the latest version?", fake_policy)

    assert calls["n"] == 2, f"grounded done was needlessly bounced ({calls['n']} calls)"
    assert "3.13.6" in json.dumps(result)


@pytest.mark.asyncio
async def test_no_bounce_on_non_value_seeking_bare_done():
    sdk = HydraSDK()
    orch = _make_orchestrator(sdk)
    orch.sdk.refresh_schemas = AsyncMock()
    orch.call_tool = AsyncMock()
    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        return ("done", {})  # bare done on an ACTION goal (not value-seeking)

    # An action goal with no value to report: a bare done must be accepted, not
    # bounced (bouncing here would thrash a legitimately-complete action run).
    await _run(orch, "s-b5", _mounted("s-b5"),
                        "scroll to the bottom of the page", fake_policy)

    assert calls["n"] == 1, f"a non-value bare done was bounced ({calls['n']} calls)"


# --- Retrieved content but NO answer (live C12: dump_grep, not genuine) -----
#
# Case (b) of `_grounding_bounce_reason` fired only when NO tool had executed,
# on the documented reasoning that "a read has run and come up empty" is an
# honest couldn't-find-it and nagging it is futile thrash. That conflates "a read
# executed" with "the read found nothing".
#
# LIVE C12 (Stack Exchange API, goal "What is the core claim of the top-voted
# answer...?"), 3 steps, all static_data_query:
#     query="top-voted answer body core claim"  -> matches: []
#     path="items.0.body"                       -> data: "<p>...branch prediction fail..."
#     query="branch prediction fail sorted..."   -> matches: []
# The second read SUCCEEDED and returned the answer body. The driver then stopped
# with no answer text, the bounce declined to fire because a tool HAD executed,
# and the harness had to grep the needle out of the raw dump -> pass_kind
# dump_grep / answer_kind raw_evidence rather than a genuine synthesized answer.
#
# So an empty answer must ALSO bounce when the run has substantive content in
# hand. The "every read came up empty" exemption is preserved exactly, because
# `_evidence_payload_text` already returns None for a payload carrying no
# evidence fields ("e.g. a query that matched nothing") -- reusing that existing
# discriminator rather than adding a second notion of "found something".


def _read_step(tool: str, output: dict) -> dict:
    return {"step": 1, "tool": tool, "status": "completed", "success": True, "output": output}


C12_GOAL = "What is the core claim of the top-voted answer to this Stack Overflow question?"


def test_bounce_when_a_read_returned_content_but_the_answer_is_empty():
    history = [
        _read_step("direct_fetch_data", {"query": "core claim", "matches": []}),
        _read_step("direct_fetch_data", {"path": "items.0.body",
                                        "data": "<p>You are a victim of branch prediction fail.</p>"}),
    ]
    reason = _grounding_bounce_reason(C12_GOAL, None, history)
    assert reason is not None, (
        "content was retrieved and the run stopped with no answer -- that is a "
        "premature stop, not an honest couldn't-find-it"
    )


def test_no_bounce_when_every_read_came_up_empty():
    """The documented exemption, preserved: reads ran and found nothing, so
    nagging the model to 'go read' is futile thrash."""
    history = [
        _read_step("direct_fetch_data", {"query": "core claim", "matches": []}),
        _read_step("direct_fetch_data", {"query": "something else", "matches": []}),
    ]
    assert _grounding_bounce_reason(C12_GOAL, None, history) is None


def test_no_bounce_for_an_action_goal_that_retrieved_content():
    """An action goal (no question mark, no value-seeking marker) legitimately
    ends without an answer -- e.g. the C24 checkout and C15 edit classes."""
    history = [_read_step("extract_page_content", {"content": "Thank you for your order"})]
    goal = "Add the item to the cart and complete the checkout"
    assert _grounding_bounce_reason(goal, None, history) is None


def test_exact_c12_shape_bounces():
    """All three live steps in order, including the trailing empty query."""
    history = [
        _read_step("direct_fetch_data", {"query": "top-voted answer body core claim", "matches": []}),
        _read_step("direct_fetch_data", {"path": "items.0.body",
                                         "data": "<p><strong>You are a victim of branch prediction fail.</strong></p>"}),
        _read_step("direct_fetch_data", {"query": "branch prediction fail sorted data", "matches": []}),
    ]
    assert _grounding_bounce_reason(C12_GOAL, None, history) is not None
