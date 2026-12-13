"""C-INTERACT 4d (APP-14, FORM-26, SHOP-08): drag is one mechanism, three asks.

A slider handle, a drag-and-drop list, a price filter and a map pan are ONE
gesture -- press, move, release -- and there was no action for it at all. A
custom (non-``<input type=range>``) slider offers nothing to click and nothing
to type into, so the control was unreachable by construction however many other
tools compiled.

Two things this file is really guarding:

1. THE REGISTRY. ``runtime/bindings.py`` says it in its own comment: omitting an
   action from a registry does not hide the tool, it makes it "a tool that
   exists right up until it is used" -- the driver picks it and only then does
   binding raise "unsupported legacy action". So the test walks every registry
   and asserts the new action is present in each, rather than testing the happy
   path only.

2. THE COST. ``MAX_TOKENS_DEFAULT`` is 4000 and every entry in
   ``_CONTROL_PRIMITIVE_TOOLS`` is stamped ``always_available``; a live run has
   been logged dropping 22 tools. One parameterised ``drag_element`` is why this
   is one entry rather than three (drag_slider / drop_on / pan), and the budget
   assertion is what stops the NEXT primitive silently evicting page tools.
"""
from __future__ import annotations

import json

import pytest

from hydra_aci.action_executor import _BROWSER_ACTIONS as EXECUTOR_ACTIONS
from hydra_aci.action_executor import (
    _H5_ACTION_METHODS,
    _H5_ENFORCED_ACTIONS,
    ActionExecutor,
)
from hydra_aci.heads.head4_schema import MAX_TOKENS_DEFAULT, _CONTROL_PRIMITIVE_TOOLS
from hydra_aci.heads.head5_camouflage import BiometricCamouflage
from hydra_aci.runtime.bindings import _BROWSER_ACTIONS as BINDING_ACTIONS
from hydra_aci.side_effects import SideEffect, classify_tool_operation
from hydra_aci.verifier import TraceVerifier


# --------------------------------------------------------------------------
# 1. the registries
# --------------------------------------------------------------------------

def test_drag_is_present_in_every_registry_that_can_veto_it():
    assert "drag" in EXECUTOR_ACTIONS, "action_executor._BROWSER_ACTIONS"
    assert "drag" in BINDING_ACTIONS, (
        "runtime.bindings._BROWSER_ACTIONS -- without this the tool compiles, the "
        "driver picks it, and binding raises 'unsupported legacy action' at "
        "EXECUTION time"
    )
    assert "drag" in TraceVerifier._BROWSER_ACTIONS, "verifier._BROWSER_ACTIONS"
    assert "drag" in _H5_ENFORCED_ACTIONS, "pointer work must be H5-governed"
    assert _H5_ACTION_METHODS["drag"] == "human_drag"
    assert hasattr(BiometricCamouflage, "human_drag"), "the H5 primitive itself"
    assert any(t["meta"]["action"] == "drag" for t in _CONTROL_PRIMITIVE_TOOLS), (
        "head4_schema._CONTROL_PRIMITIVE_TOOLS"
    )


def test_drag_has_an_executor_dispatch_branch():
    assert callable(getattr(ActionExecutor, "_drag", None))


def test_drag_is_not_classified_read_only():
    """A drag moves a slider / drops a card / re-orders a list: it CHANGES PAGE
    STATE. Letting a new browser action default into the read-only allow-set
    would exempt a state-changing gesture from every mutation check."""
    assert classify_tool_operation({"action": "drag"}) is not SideEffect.READ_ONLY


# --------------------------------------------------------------------------
# 2. the cost
# --------------------------------------------------------------------------

def test_the_control_primitive_budget_cannot_silently_evict_page_tools():
    """Every control primitive is stamped always_available, so it is RESERVED
    against the same 4000-token budget the page's own tools compete for. This
    ceiling is the gate the next primitive has to pass."""
    serialized = json.dumps(_CONTROL_PRIMITIVE_TOOLS)
    approx_tokens = len(serialized) / 4  # the usual 4-chars-per-token rule of thumb
    assert approx_tokens < 0.25 * MAX_TOKENS_DEFAULT, (
        f"control primitives now reserve ~{approx_tokens:.0f} tokens of the "
        f"{MAX_TOKENS_DEFAULT}-token budget; every one evicts a real page tool"
    )


def test_drag_is_one_parameterised_primitive_not_three_narrow_ones():
    drags = [t for t in _CONTROL_PRIMITIVE_TOOLS if t["meta"]["action"] == "drag"]
    assert len(drags) == 1
    props = drags[0]["parameters"]["properties"]
    assert {"source", "target", "dx", "dy"} <= set(props), (
        "one primitive must cover drop-on-element AND drag-by-offset"
    )


# --------------------------------------------------------------------------
# 3. the behaviour -- and above all, honesty about it
# --------------------------------------------------------------------------

class _FakeElement:
    def __init__(self, box=None):
        self._box = box or {"x": 10.0, "y": 20.0, "width": 10.0, "height": 10.0}

    async def bounding_box(self):
        return self._box


class _FakeMouse:
    def __init__(self):
        self.events: list = []

    async def move(self, x, y, **_kw):
        self.events.append(("move", round(x), round(y)))

    async def down(self, **_kw):
        self.events.append(("down",))

    async def up(self, **_kw):
        self.events.append(("up",))


class _FakePage:
    url = "https://example.test/slider"

    def __init__(self, element=None, values=("0|0",)):
        self.mouse = _FakeMouse()
        self._element = element or _FakeElement()
        self.values = list(values)

    async def wait_for_selector(self, _sel, timeout=None):
        return self._element

    async def evaluate(self, _js, *_a):
        return list(self.values)


def _camouflage():
    cam = BiometricCamouflage()
    cam.typo_rate = 0.0
    return cam


@pytest.mark.asyncio
async def test_a_drag_presses_moves_and_releases_in_that_order():
    """A press-then-jump-then-release is not a drag to any real widget: jQuery
    UI draggables, HTML5 dragover and every custom price filter listen for the
    moves in between."""
    page = _FakePage(values=["0|0"])
    executor = ActionExecutor(sdk=None)

    async def changed(_js, *_a):
        # the widget moved: after the gesture the page reports a new value
        page.values = ["4|4"] if page.mouse.events else ["0|0"]
        return list(page.values)

    page.evaluate = changed

    result = await executor._drag(
        page, {"_camouflage": _camouflage()}, {"source": "#handle", "dx": 120}
    )

    assert result["success"] is True, result
    kinds = [e[0] for e in page.mouse.events]
    assert kinds[0] == "move" and "down" in kinds and kinds[-1] == "up"
    assert kinds.count("down") == 1 and kinds.count("up") == 1
    moves_while_held = kinds[kinds.index("down") + 1: kinds.index("up")]
    assert moves_while_held.count("move") >= 5, (
        f"only {moves_while_held.count('move')} moves while the button was held"
    )


@pytest.mark.asyncio
async def test_a_drag_that_changed_nothing_is_reported_as_a_failure():
    """SILENT WRONGNESS. A drag that moved the pointer but left the page exactly
    as it was means the filter was never set -- and a run that reports success
    there has produced a confident wrong answer. The page is snapshotted either
    side of the gesture and an unchanged page is a failure carrying evidence."""
    page = _FakePage(values=["0|0"])
    executor = ActionExecutor(sdk=None)

    result = await executor._drag(
        page, {"_camouflage": _camouflage()}, {"source": "#handle", "dx": 120}
    )

    assert result["success"] is False
    assert "did not change" in result["error"]
    assert result["drag_geometry"]["from"] != result["drag_geometry"]["to"], (
        "the gesture itself did run -- the failure is about its CONSEQUENCE"
    )


@pytest.mark.asyncio
async def test_a_drop_that_only_changed_text_is_still_seen_as_a_change():
    """MEASURED LIVE on https://the-internet.herokuapp.com/drag_and_drop: the
    columns really did swap ('A' -> 'B') and a position-and-values-only
    signature saw nothing and reported the working drag as a no-op. That false
    NEGATIVE is the mirror of the silent wrongness above and just as damaging --
    it makes the agent redo an action that already succeeded."""
    texts = iter(["A", "A", "B", "B"])

    class _TextElement(_FakeElement):
        async def inner_text(self):
            return next(texts)

    page = _FakePage(element=_TextElement())
    result = await ActionExecutor(sdk=None)._drag(
        page, {"_camouflage": _camouflage()}, {"source": "#column-a", "target": "#column-b"}
    )

    assert result["success"] is True, result
    assert result["page_state_before"]["source_text"] == "A"
    assert result["page_state_after"]["source_text"] == "B"


@pytest.mark.asyncio
async def test_a_drag_with_nowhere_to_go_is_refused_before_it_touches_the_page():
    page = _FakePage()
    executor = ActionExecutor(sdk=None)

    result = await executor._drag(page, {"_camouflage": _camouflage()}, {"source": "#h"})

    assert result["success"] is False
    assert "target" in result["error"] and "dx" in result["error"]
    assert page.mouse.events == [], "the page was touched despite an unusable request"


@pytest.mark.asyncio
async def test_an_unresolvable_handle_is_a_named_failure_not_a_crash():
    class _NoMatch(_FakePage):
        async def wait_for_selector(self, _sel, timeout=None):
            raise TimeoutError("no such element")

    page = _NoMatch()
    cam = _camouflage()

    async def no_match(*_a, **_kw):
        return None

    cam.adaptive_locate = no_match
    result = await ActionExecutor(sdk=None)._drag(
        page, {"_camouflage": cam}, {"source": "#gone", "dx": 10}
    )

    assert result["success"] is False
    assert "#gone" in result["error"]


@pytest.mark.asyncio
async def test_an_offscreen_source_fails_loudly_rather_than_dragging_from_nowhere():
    class _Invisible(_FakeElement):
        async def bounding_box(self):
            return None

    page = _FakePage(element=_Invisible())
    result = await ActionExecutor(sdk=None)._drag(
        page, {"_camouflage": _camouflage()}, {"source": "#h", "dx": 10}
    )

    assert result["success"] is False
    assert "visible" in result["error"]
