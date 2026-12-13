"""`visual_mark` computes the id->label map and then hides it from the driver.

MEASURED on C24 (saucedemo checkout), the class that fails by a one-to-two step
margin after burning all 22 of its steps. Its tail:

    16 visual_mark  {}
    17 evaluate_js  querySelectorAll('*') ...
    18 evaluate_js  querySelectorAll('[data-hydra-mark]') ...
    19 evaluate_js  {marks:[],targets:[]} querySel...
    20 visual_mark  {}
    21 id_click     {"id": 5, "target": "Finish"}

Three consecutive hand-written JS expressions, all reading back the marks the
run had just drawn, so the driver could learn which id to click. Three
different expressions, so the repeated-call guard cannot fire. Three steps, in
a class whose two board runs both ended at exactly 22 of 22.

The map already exists. `_visual_mark` evaluates `JS_VISUAL_MARK`, which builds
`{labelId: {label, tag, role, type, has_href, disabled}}` -- keyed by exactly
the id `id_click(id=N)` consumes -- and returns it as `element_map`, while
`details` says only "Visual bounding boxes drawn. Take a screenshot."

`_snippet_text` renders `details` and does NOT render `element_map`, so the
driver is told that something happened and never told WHAT. That is the same
asymmetry `f377abe` fixed for clicks ("Clicked 'Save'" -> "... The page now
says: ..."), and the fix here is the same shape: render what we already
measured into the field the driver actually reads.

BOUNDED on purpose: a marked page can carry hundreds of controls, and Head 4
already drops tools at a 4,000-token budget. An unbounded dump would trade
three wasted steps for a poisoned context.
"""

from __future__ import annotations

import pytest

from hydra_aci.action_executor import ActionExecutor


class _Page:
    def __init__(self, mapping):
        self._mapping = mapping

    async def evaluate(self, _script):
        return self._mapping


#: The REAL shape JS_VISUAL_MARK produces (action_executor.py:169) -- keyed by
#: the id `id_click` takes, valued by a descriptor, NOT a bare label string.
_MAP = {
    "1": {"label": "Cancel", "tag": "button", "role": "", "type": "button",
          "has_href": False, "disabled": False},
    "5": {"label": "Finish", "tag": "button", "role": "", "type": "submit",
          "has_href": False, "disabled": False},
}


def _executor() -> ActionExecutor:
    return ActionExecutor.__new__(ActionExecutor)


@pytest.mark.asyncio
async def test_details_names_the_marked_controls() -> None:
    """THE DEFECT: the driver could not learn that 5 is Finish without three
    hand-written evaluate_js steps."""
    page = _Page(_MAP)
    result = await _executor()._visual_mark(page)
    details = str(result.get("details") or "")
    assert "5" in details and "Finish" in details, details
    assert "Cancel" in details


@pytest.mark.asyncio
async def test_the_machine_readable_map_is_still_returned() -> None:
    """STRICTLY ADDITIVE: nothing that consumed element_map may break."""
    page = _Page(_MAP)
    result = await _executor()._visual_mark(page)
    assert result["element_map"] == _MAP
    assert result["success"] is True


@pytest.mark.asyncio
async def test_a_large_map_is_bounded() -> None:
    """THE BOUND: a marked page can carry hundreds of controls and Head 4
    already drops tools at 4,000 tokens. Three saved steps must not cost a
    poisoned context."""
    page = _Page({str(i): {"label": f"Control number {i}", "tag": "button",
                            "role": "", "type": "", "has_href": False,
                            "disabled": False} for i in range(1, 301)})
    result = await _executor()._visual_mark(page)
    details = str(result.get("details") or "")
    assert len(details) < 2000, len(details)
    # It must still say that it truncated, or a reader would think 300 controls
    # were all there is.
    assert "300" in details or "more" in details.lower()


@pytest.mark.asyncio
async def test_an_empty_map_says_so_plainly() -> None:
    """Marking a page with nothing markable is a real outcome the driver has to
    act on -- it must not read as success with controls available."""
    result = await _executor()._visual_mark(_Page({}))
    details = str(result.get("details") or "").lower()
    assert "no" in details or "0" in details


@pytest.mark.asyncio
async def test_a_non_dict_mapping_does_not_crash() -> None:
    """The page is a third party; JS_VISUAL_MARK's return is not a contract we
    control at runtime."""
    for weird in (None, [], "boxes drawn", 7):
        result = await _executor()._visual_mark(_Page(weird))
        assert result["success"] is True
        assert isinstance(result.get("details"), str)
