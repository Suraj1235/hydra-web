"""Mutating JS must not substitute for an available actuator tool.

Hydra offers `evaluate_javascript` as a reserved always-available tool, so a driver
can accomplish a click or a fill by injecting values/events directly. That LOOKS
successful and is substantively wrong: it bypasses H5 (the camouflage/actuator path),
which is why the board's own verifiers refuse to count it -- "evaluate_js
value-injection does NOT count -- that bypasses H5".

TWO live failures at HEAD, same mechanism, both far under the read-substitution
guard's 4-consecutive-reads threshold, which is why counting reads was the wrong
lever:
  C15 (CC)  1 step, actions={'evaluate_js': 1}. typed_ref=True typed_category=True
            ok_browser_steps=0 -- ONE injection did all the typing. The task was
            substantively done and correctly scored a failure.
  C10 (CC)  4 steps, evaluate_js x2 in place of clicks -> ok_browser_steps=2 against
            a >=3 requirement.

`orchestrator` already carries the exact classifier this needs (`_JS_MUTATION_TOKENS`
/ `_js_expression_is_read_only`), used today to collapse read-only JS for the
repeated-read guard. Its comment records the current decision -- "MUTATING JS is a
real action and is never intercepted" -- which is deliberately narrowed here rather
than reversed: mutating JS is intercepted ONLY when an equivalent actuator tool is on
the menu, so there is always a better alternative available and a JS click-through on
a page with no actuator is untouched.

READ-ONLY JS IS NEVER TOUCHED. A live C25 passed with evaluate_js x7 doing
inspection, and that must stay exactly as it is.
"""
from __future__ import annotations

import importlib

import pytest
from unittest.mock import AsyncMock

from hydra_aci.sdk import HydraSDK

GOAL = "Add a citation to the page and click Show preview"


def _tool(name, action):
    return {
        "name": name,
        "description": f"{action} the thing",
        "parameters": {"type": "object", "properties": {}},
        "meta": {"action": action},
    }


def _mounted(session_id: str, *, with_actuator: bool) -> dict:
    tools = [_tool("evaluate_javascript", "evaluate_js")]
    if with_actuator:
        tools += [_tool("click_show_preview", "click"), _tool("input_wikitext", "type")]
    return {
        "session_id": session_id,
        "tools": tools,
        "capabilities": [],
        "browser_launched": True,
    }


# The live C15 shape: one injection setting a field's value.
C15_INJECTION = (
    "(()=>{const t=document.querySelector('#wpTextbox1');"
    "t.value=t.value+'<ref>x</ref>[[Category:Test]]';"
    "t.dispatchEvent(new Event('input',{bubbles:true}));return 'ok'})()"
)
READ_ONLY_JS = (
    "JSON.stringify(Array.from(document.querySelectorAll('button')).map(b=>b.textContent))"
)


async def _drive(orch, mounted, expression, session_id, *, adapt=True):
    """Ask for the JS expression; if a corrective note comes back, ADAPT to the
    actuator the way a real driver would. `adapt=False` models a stubborn driver that
    keeps re-requesting the same JS -- used to pin the bounded release.

    Returns (executed_tools, notes_seen).
    """
    executed: list = []
    notes: list = []

    def policy(goal, tools, history):
        fresh = [
            h for h in history
            if isinstance(h, dict) and h.get("tool") == "actuator_preferred"
        ]
        notes.extend(n for n in fresh if n not in notes)
        if executed:
            return ("done", {"answer": "done"})
        if notes and adapt:
            return ("click_show_preview", {})
        return ("evaluate_javascript", {"expression": expression})

    async def fake_call_tool(session_id_, tool_name, arguments):
        executed.append(tool_name)
        return {
            "step": 1, "tool": tool_name, "status": "completed", "success": True,
            "output": {"result": "ok"},
        }

    orch.call_tool = fake_call_tool
    await orch._agent_loop(session_id, mounted, GOAL, 5, policy)
    return executed, notes


def _fresh():
    om = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orch = om.RuntimeOrchestrator(sdk)
    sdk.refresh_schemas = AsyncMock()
    return sdk, orch


async def _teardown(sdk):
    for sid in tuple(sdk.kernel.sessions):
        await sdk.kernel.delete_session(sid)
    await sdk.stop()


@pytest.mark.asyncio
async def test_mutating_js_is_refused_when_an_actuator_exists():
    sdk, orch = _fresh()
    try:
        executed, notes = await _drive(
            orch, _mounted("s-mut", with_actuator=True), C15_INJECTION, "s-mut"
        )
    finally:
        await _teardown(sdk)

    assert "evaluate_javascript" not in executed, (
        "a value-injection ran while click/type tools were on the menu -- that "
        "bypasses H5 and the board verifiers refuse to count it (live C15: "
        "ok_browser_steps=0 despite both edits landing)"
    )
    assert notes, "no corrective note told the driver to use the actuator instead"
    assert all(n.get("synthetic") is True and n.get("executed") is False for n in notes)
    assert "click_show_preview" in executed, (
        "the driver adapted to the note but the actuator never ran"
    )


@pytest.mark.asyncio
async def test_a_stubborn_driver_is_released_after_the_bounded_redirects():
    """The redirect is BOUNDED like every other corrective note. A driver that keeps
    re-requesting the same JS must eventually be allowed through rather than
    deadlocking the run -- observed while writing this file: an unrealistic stub that
    never adapted looped until the bound released it, which is correct behaviour and
    was my test being wrong, not the guard."""
    sdk, orch = _fresh()
    try:
        executed, notes = await _drive(
            orch, _mounted("s-stub", with_actuator=True), C15_INJECTION, "s-stub",
            adapt=False,
        )
    finally:
        await _teardown(sdk)

    assert len(notes) == orch._MAX_ACTUATOR_REDIRECTS, (
        f"expected exactly {orch._MAX_ACTUATOR_REDIRECTS} redirects, got {len(notes)}"
    )
    assert "evaluate_javascript" in executed, "the run deadlocked instead of releasing"


@pytest.mark.asyncio
async def test_mutating_js_is_allowed_when_no_actuator_exists():
    """The narrowing must not become a ban: with no click/type tool available, a JS
    click-through is the only way through and must still run."""
    sdk, orch = _fresh()
    try:
        executed, _notes = await _drive(
            orch, _mounted("s-nomut", with_actuator=False), C15_INJECTION, "s-nomut"
        )
    finally:
        await _teardown(sdk)

    assert "evaluate_javascript" in executed, (
        "mutating JS was refused with no actuator alternative on the menu"
    )


@pytest.mark.asyncio
async def test_read_only_js_is_never_intercepted():
    """Inspection JS must pass through untouched even with actuators present -- a
    live C25 passed using evaluate_js x7 to inspect."""
    sdk, orch = _fresh()
    try:
        executed, notes = await _drive(
            orch, _mounted("s-read", with_actuator=True), READ_ONLY_JS, "s-read"
        )
    finally:
        await _teardown(sdk)

    assert "evaluate_javascript" in executed, "read-only inspection JS was refused"
    assert not notes, "read-only JS triggered the actuator-preference note"
