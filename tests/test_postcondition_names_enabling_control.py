"""A failed field-write postcondition must name the controls that could enable the field.

ROOT CAUSE, confirmed live with plain patchright on Wikipedia's sandbox editor:
    before fill        : 333 chars
    fill WITHOUT click : 333 chars, landed=False      <- the "silent no-op"
    clicked 'Start editing'
    fill AFTER  click  :  55 chars, landed=True       <- fill works perfectly
The textarea is present, visible and NOT readonly, yet every write is a silent no-op until
that onboarding control is clicked.

The live C15 traces contain both halves:
    run that PASSED : type->FAILED, click 'Start editing'->success, type->SUCCESS
    runs that FAILED: every type FAILED, neither ever clicked it

The driver receives only `error: "postcondition failed"` -- a bare string with nothing to
act on. THIS is the path the live symptom takes (`_type`'s own not-filled branch is not
reached, because `_fill_resolved_element` returns True when no exception is raised), which
is why an earlier attempt to enrich that other message was reverted before commit.

A census, not a guess: Hydra reports the controls that exist and lets the driver choose. It
never clicks anything on the driver's behalf.
"""
from __future__ import annotations

import pytest

from hydra_aci.action_executor import ActionExecutor


class _Page:
    def __init__(self, labels=None, raises=False):
        self.labels = labels
        self.raises = raises

    async def evaluate(self, expr, *a):
        if self.raises:
            raise RuntimeError("page gone")
        return self.labels


@pytest.mark.asyncio
async def test_hint_names_the_clickable_controls():
    hint = await ActionExecutor._field_enable_hint(
        _Page(["Start editing", "Show preview", "Publish changes"])
    )
    assert "Start editing" in hint
    assert "click it first" in hint.lower() or "reveal" in hint.lower()


@pytest.mark.asyncio
async def test_hint_is_empty_when_no_controls_are_present():
    """No candidates means no advice -- an empty list must not produce noise."""
    assert await ActionExecutor._field_enable_hint(_Page([])) == ""


@pytest.mark.asyncio
async def test_hint_never_raises_when_the_page_is_unusable():
    """Best-effort: a dead page must not turn a reported failure into a crash."""
    assert await ActionExecutor._field_enable_hint(_Page(raises=True)) == ""


@pytest.mark.asyncio
async def test_hint_is_bounded():
    """A page with hundreds of buttons must not flood the driver's prompt."""
    hint = await ActionExecutor._field_enable_hint(
        _Page([f"Button {i}" for i in range(200)])
    )
    assert hint.count("Button") <= 8, "hint is unbounded"
