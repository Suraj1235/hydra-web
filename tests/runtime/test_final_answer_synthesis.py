"""Final-answer synthesis: compose a prose answer from gathered evidence.

Hydra's post-loop chain is grounded `policy_answer` -> `_derive_multisource_answer`
-> `_derive_answer_from_evidence` -> visual escalation. The third of those returns
the LAST successful step's evidence content VERBATIM -- a page blob, not an answer.
So a PROSE goal had no real fallback: it passed only if that one blob happened to
contain the words a verifier wanted. There is no synthesis-from-gathered-evidence
step anywhere in the product (the board harness has its own; Hydra does not).

That is the mechanism behind the `dump_grep` classes. Live C12: `path=items.0.body`
returned the top answer's full body, the run stopped without stating an answer, and
the harness had to grep the needle out of the raw dump. Kimi's C19 and C14 still ride
`dump_grep` on exactly this gap.

Design constraints, each of which is a test below:
  * It must NOT be a fabrication path. A synthesized answer is put through the SAME
    `_answer_grounded_in_evidence` check as a policy answer, and discarded if it
    fails -- falling back to the deterministic blob, which is grounded by
    construction.
  * It must run BEFORE the verbatim-blob fallback. That fallback is almost always
    non-empty, so synthesis placed after it would never execute.
  * It must be a no-op with no LLM configured, so the structured/keyless-less paths
    behave exactly as before.
  * It must not fire on ACTION goals (a checkout does not want a prose answer), nor
    when the driver already gave a grounded answer.
"""
from __future__ import annotations

import importlib
import logging

import pytest
from unittest.mock import AsyncMock

from hydra_aci.sdk import HydraSDK

VALUE_GOAL = "What is the core claim of the top-voted answer?"
ACTION_GOAL = "Add the item to the cart and complete the checkout"

EVIDENCE = (
    "You are a victim of branch prediction fail. Consider a railroad junction: the "
    "processor guesses which way the branch goes and speculatively executes."
)


def _mounted(session_id: str) -> dict:
    return {
        "session_id": session_id,
        "tools": [
            {
                "name": "direct_fetch_data",
                "description": "reads the page",
                "parameters": {"type": "object", "properties": {}},
                "meta": {"action": "static_data_query"},
            }
        ],
        "capabilities": [],
        "browser_launched": False,
    }


async def _run_to_bare_done(orch, goal, session_id):
    """One successful read that returns real content, then a bare `done` carrying no
    answer -- the live C12 shape."""
    calls = {"n": 0}

    def policy(goal_, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("direct_fetch_data", {"path": "items.0.body"})
        return ("done", {})

    async def fake_call_tool(session_id_, tool_name, arguments):
        return {
            "step": 1, "tool": tool_name, "status": "completed", "success": True,
            "output": {"data": EVIDENCE},
        }

    orch.call_tool = fake_call_tool
    return await orch._agent_loop(session_id, _mounted(session_id), goal, 6, policy)


def _answer_of(result) -> str:
    ans = result.get("answer")
    return ans.strip() if isinstance(ans, str) else ""


@pytest.mark.asyncio
async def test_synthesis_states_an_answer_when_the_driver_gave_none(monkeypatch):
    om = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orch = om.RuntimeOrchestrator(sdk)
    sdk.refresh_schemas = AsyncMock()

    seen: list = []

    async def fake_llm(prompt, *, vault=None):
        seen.append(prompt)
        # Grounded: every significant token appears in the evidence.
        return "The core claim is that this is a branch prediction fail."

    monkeypatch.setattr("hydra_aci.llm_policy.async_call_llm", fake_llm)
    try:
        result = await _run_to_bare_done(orch, VALUE_GOAL, "s-syn")
    finally:
        for sid in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(sid)
        await sdk.stop()

    assert seen, "synthesis was never attempted despite retrieved content and no answer"
    assert "branch prediction" in _answer_of(result).lower(), (
        f"the synthesized answer did not reach the result: {_answer_of(result)!r}"
    )
    # The evidence must be IN the prompt -- synthesis from nothing is fabrication.
    assert "branch prediction" in seen[0].lower()


@pytest.mark.asyncio
async def test_ungrounded_synthesis_is_discarded(monkeypatch):
    """The anti-fabrication requirement. A synthesized answer whose claims are absent
    from the evidence must be thrown away, leaving the deterministic blob."""
    om = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orch = om.RuntimeOrchestrator(sdk)
    sdk.refresh_schemas = AsyncMock()

    async def fabricating_llm(prompt, *, vault=None):
        return "The core claim concerns quantum tunnelling in superconductors."

    monkeypatch.setattr("hydra_aci.llm_policy.async_call_llm", fabricating_llm)
    try:
        result = await _run_to_bare_done(orch, VALUE_GOAL, "s-fab")
    finally:
        for sid in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(sid)
        await sdk.stop()

    answer = _answer_of(result).lower()
    assert "quantum tunnelling" not in answer, (
        "an ungrounded synthesized answer was stamped -- this is a fabrication path"
    )
    assert answer, "the deterministic evidence fallback was lost"


@pytest.mark.asyncio
async def test_no_synthesis_when_the_driver_already_answered(monkeypatch):
    om = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orch = om.RuntimeOrchestrator(sdk)
    sdk.refresh_schemas = AsyncMock()

    called: list = []

    async def fake_llm(prompt, *, vault=None):
        called.append(prompt)
        return "should not be used"

    monkeypatch.setattr("hydra_aci.llm_policy.async_call_llm", fake_llm)

    calls = {"n": 0}

    def policy(goal_, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("direct_fetch_data", {})
        return ("done", {"answer": "It is a branch prediction fail."})

    async def fake_call_tool(session_id_, tool_name, arguments):
        return {
            "step": 1, "tool": tool_name, "status": "completed", "success": True,
            "output": {"data": EVIDENCE},
        }

    orch.call_tool = fake_call_tool
    try:
        result = await orch._agent_loop("s-has", _mounted("s-has"), VALUE_GOAL, 6, policy)
    finally:
        for sid in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(sid)
        await sdk.stop()

    assert not called, "spent an LLM call although the driver's answer was grounded"
    assert "branch prediction" in _answer_of(result).lower()


@pytest.mark.asyncio
async def test_no_synthesis_for_an_action_goal(monkeypatch):
    """A checkout does not want a prose answer composed for it."""
    om = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orch = om.RuntimeOrchestrator(sdk)
    sdk.refresh_schemas = AsyncMock()

    called: list = []

    async def fake_llm(prompt, *, vault=None):
        called.append(prompt)
        return "nope"

    monkeypatch.setattr("hydra_aci.llm_policy.async_call_llm", fake_llm)
    try:
        await _run_to_bare_done(orch, ACTION_GOAL, "s-act")
    finally:
        for sid in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(sid)
        await sdk.stop()

    assert not called, "synthesized a prose answer for an action goal"


@pytest.mark.asyncio
async def test_no_llm_configured_leaves_behaviour_unchanged(monkeypatch):
    """Structured/keyless-less paths must behave exactly as before: the LLM raising
    falls through to the deterministic evidence answer, never crashes the run."""
    om = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orch = om.RuntimeOrchestrator(sdk)
    sdk.refresh_schemas = AsyncMock()

    async def no_llm(prompt, *, vault=None):
        raise RuntimeError("no LLM provider configured")

    monkeypatch.setattr("hydra_aci.llm_policy.async_call_llm", no_llm)
    try:
        result = await _run_to_bare_done(orch, VALUE_GOAL, "s-nollm")
    finally:
        for sid in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(sid)
        await sdk.stop()

    assert "branch prediction" in _answer_of(result).lower(), (
        "a failing LLM lost the deterministic evidence answer"
    )


@pytest.mark.asyncio
async def test_unknown_reply_says_so_in_the_log(monkeypatch, caplog):
    """A synthesis that DECLINED must say so, not return None in silence.

    The two returns for "model replied UNKNOWN" and "reply was not a string" were
    the only unlogged exits left, and that made the feature undiagnosable exactly
    when it mattered: chasing a live C19 `dump_grep`, the absence of any synthesis
    log line was equally consistent with "never called" and "called, model said
    UNKNOWN". Every other exit -- not-value-seeking, no-evidence, ungrounded,
    unavailable, success -- already logs, so this closes the last blind spot rather
    than adding a new mechanism.
    """
    om = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orch = om.RuntimeOrchestrator(sdk)
    sdk.refresh_schemas = AsyncMock()

    async def declining_llm(prompt, *, vault=None):
        return "UNKNOWN"

    monkeypatch.setattr("hydra_aci.llm_policy.async_call_llm", declining_llm)
    caplog.set_level(logging.INFO, logger="hydra_aci.runtime.orchestrator")
    try:
        await _run_to_bare_done(orch, VALUE_GOAL, "s-unknown")
    finally:
        for sid in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(sid)
        await sdk.stop()

    msgs = [r.getMessage() for r in caplog.records]
    assert any("synthesis declined" in m for m in msgs), (
        "an UNKNOWN synthesis reply exited without logging a reason; "
        f"synthesis lines seen: {[m for m in msgs if 'synthesis' in m]}"
    )


@pytest.mark.asyncio
async def test_synthesis_window_keeps_later_tool_evidence(monkeypatch):
    """A large early API response must not hide a later result needed by the goal.

    The live map case retrieved the route distance from OSRM and a nearby place
    from a later lookup. The first response filled the flat prompt window, so the
    synthesizer never saw the place and declined an otherwise answerable goal.
    """
    om = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orch = om.RuntimeOrchestrator(sdk)
    seen: list[str] = []

    async def fake_llm(prompt, *, vault=None):
        seen.append(prompt)
        assert '"distance": 1040.8' in prompt
        assert "South Bank" in prompt
        return "The driving distance is 1040.8 m; a nearby point is South Bank."

    monkeypatch.setattr("hydra_aci.llm_policy.async_call_llm", fake_llm)
    history = [
        {
            "tool": "route_api",
            "status": "completed",
            "success": True,
            "output": {
                "body": '{"distance": 1040.8, "geometry": "' + ("x" * 20_000) + '"}'
            },
        },
        {
            "tool": "nearby_lookup",
            "status": "completed",
            "success": True,
            "output": {"body": '{"display_name": "South Bank, Waterloo, London"}'},
        },
    ]

    try:
        answer = await orch._synthesize_answer_from_evidence(
            "Read the driving distance and name one nearby point of interest.", history
        )
    finally:
        await sdk.stop()

    assert seen
    assert answer == "The driving distance is 1040.8 m; a nearby point is South Bank."


@pytest.mark.asyncio
async def test_synthesis_window_reclaims_unused_share_for_long_later_source(monkeypatch):
    """A short source must donate unused quota to a long answer-bearing source."""
    om = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orch = om.RuntimeOrchestrator(sdk)
    seen: list[str] = []
    # Keep the answer inside the per-source 12 KB focus window but beyond the
    # old fixed 6 KB half-share, isolating quota redistribution from focusing.
    filler = " ".join(["exact launch code reported context"] * 12)
    long_source = "\n".join(
        [f"Exact launch code reported context {index}: {filler}" for index in range(19)]
        + ["The exact launch code reported was ALPHA-4242."]
    )

    async def fake_llm(prompt, *, vault=None):
        seen.append(prompt)
        assert "ALPHA-4242" in prompt
        assert len(prompt.split("Retrieved content:\n", 1)[1]) < (
            om.PROMPT_RENDER_WINDOW + 200
        )
        return "The exact launch code was ALPHA-4242."

    monkeypatch.setattr("hydra_aci.llm_policy.async_call_llm", fake_llm)
    history = [
        {
            "tool": "brief_status",
            "status": "completed",
            "success": True,
            "output": {"body": "Status source: available."},
        },
        {
            "tool": "long_report",
            "status": "completed",
            "success": True,
            "output": {"body": long_source},
        },
    ]

    try:
        answer = await orch._synthesize_answer_from_evidence(
            "What exact launch code was reported?", history
        )
    finally:
        await sdk.stop()

    assert seen
    assert answer == "The exact launch code was ALPHA-4242."
