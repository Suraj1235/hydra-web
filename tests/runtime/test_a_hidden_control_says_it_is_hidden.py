"""When an actuator fails, the driver must learn WHY, not just that it timed out.

MEASURED on the C17c class, in the runs that fail:

    ERROR: select_option failed: Page.select_option: Timeout 10000ms exceeded.

That is everything the driver is told. The control exists in the DOM -- it is
inside a **collapsed tab panel** with a 0x0 bounding box, so Playwright waits out
its actionability timeout and gives up. Told only "timeout", the driver cannot
distinguish "this control is not on the page" from "this control is one click
away behind a section that is shut", so its next move was to put the values in a
request URL -- which the class verifier correctly rejects.

The remedy the driver needs is one sentence, and Hydra already knows it: the
element was found by the selector, it simply has no box.

⚠ THE TIMEOUT ITSELF IS NOT SHORTENED, deliberately. Playwright's actionability
wait is what lets a legitimately slow-hydrating control succeed; failing fast on
"no box right now" would trade a budget defect for a capability defect. This
diagnoses AFTER the failure, so the happy path is untouched and a slow control
still gets its full wait.

⚠ AND IT MUST NOT CLAIM MORE THAN IT KNOWS. An element that is genuinely absent
is reported absent -- saying "it is hidden, open its section" about a control the
page does not have would send the driver hunting for a tab that does not exist.
"""

from __future__ import annotations

import pytest

from hydra_aci.action_executor import ActionExecutor


class _Camouflage:
    """H5 stand-in whose actuation always times out, as Playwright's would."""

    async def human_select_option(self, page, selector, value):
        raise TimeoutError("Page.select_option: Timeout 10000ms exceeded.")


class _Page:
    """A page where the selector matches an element that has no bounding box."""

    def __init__(self, *, found: bool = True, boxed: bool = False) -> None:
        self._found = found
        self._boxed = boxed

    async def query_selector(self, selector):
        if not self._found:
            return None
        return _Element(boxed=self._boxed)


class _Element:
    def __init__(self, *, boxed: bool) -> None:
        self._boxed = boxed

    async def bounding_box(self):
        return {"x": 0, "y": 0, "width": 120, "height": 24} if self._boxed else None


def _meta(**over):
    meta = {"selector": 'select[name="t"]', "target_name": "t", "_camouflage": _Camouflage()}
    meta.update(over)
    return meta


@pytest.mark.asyncio
async def test_a_hidden_control_says_it_is_hidden() -> None:
    """THE DEFECT: the driver was told only that time ran out."""
    result = await ActionExecutor(sdk=None)._select_option(
        _Page(found=True, boxed=False), _meta(), {"value": "20 results"}
    )

    assert result["success"] is False
    error = str(result["error"]).lower()
    assert "not visible" in error or "hidden" in error, result["error"]


@pytest.mark.asyncio
async def test_the_message_names_the_remedy() -> None:
    """A diagnosis the driver cannot act on is a dead end. It has to say what to
    do -- open the section that contains it."""
    result = await ActionExecutor(sdk=None)._select_option(
        _Page(found=True, boxed=False), _meta(), {"value": "20 results"}
    )

    error = str(result["error"]).lower()
    assert "collapsed" in error or "section" in error or "tab" in error, result["error"]


@pytest.mark.asyncio
async def test_an_absent_control_is_not_called_hidden() -> None:
    """THE BOUND. Claiming a control is 'behind a collapsed section' when the
    page does not have it at all sends the driver hunting for a tab that does
    not exist."""
    result = await ActionExecutor(sdk=None)._select_option(
        _Page(found=False), _meta(), {"value": "20 results"}
    )

    error = str(result["error"]).lower()
    assert "collapsed" not in error, result["error"]
    assert "not found" in error or "no element" in error or "timeout" in error, result["error"]


@pytest.mark.asyncio
async def test_a_visible_control_that_still_failed_is_not_called_hidden() -> None:
    """A control WITH a box that timed out failed for some other reason; saying
    'hidden' would be a confident wrong diagnosis."""
    result = await ActionExecutor(sdk=None)._select_option(
        _Page(found=True, boxed=True), _meta(), {"value": "20 results"}
    )

    assert "collapsed" not in str(result["error"]).lower(), result["error"]


@pytest.mark.asyncio
async def test_the_original_failure_is_still_reported() -> None:
    """The diagnosis ADDS to the failure; it must not hide what actually went
    wrong, which is what a trace reader needs."""
    result = await ActionExecutor(sdk=None)._select_option(
        _Page(found=True, boxed=False), _meta(), {"value": "20 results"}
    )

    assert "timeout" in str(result["error"]).lower(), result["error"]


@pytest.mark.asyncio
async def test_a_successful_select_is_untouched() -> None:
    """The happy path does not run the diagnosis at all."""

    class _Ok:
        async def human_select_option(self, page, selector, value):
            return ["ok"]

    result = await ActionExecutor(sdk=None)._select_option(
        _Page(), _meta(_camouflage=_Ok()), {"value": "20 results"}
    )

    assert result["success"] is True


@pytest.mark.asyncio
async def test_the_driver_actually_sees_it() -> None:
    """The channel check, which this project now treats as mandatory: a tool
    error renders into the prompt as a `note:` line bounded at 600 chars, so the
    message has to fit and has to be in `error`."""
    from hydra_aci.llm_policy import _STEP_NOTE_RENDER_LIMIT

    result = await ActionExecutor(sdk=None)._select_option(
        _Page(found=True, boxed=False), _meta(), {"value": "20 results"}
    )
    rendered = str(result["error"])[:_STEP_NOTE_RENDER_LIMIT]

    assert "collapsed" in rendered.lower() or "section" in rendered.lower(), rendered
