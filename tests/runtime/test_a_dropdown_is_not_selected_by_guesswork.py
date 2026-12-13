"""A dropdown must be targeted by its real identity, never by a guess.

MEASURED LIVE on the C17c board class (mojeek preferences), running the goal with
per-step detail because the board logs at WARNING and no board artifact answers
"which tool failed":

    11 click_search_results  ok=True      <- Hydra DOES open the collapsed tab
    12 recompile_page        ok=False
    13 select_t              ok=False     <- the real blocker
    14 navigate  {"url": ".../preferences?t=20&safe=1"}   <- URL workaround
       ERROR: select_option failed: Page.select_option: Timeout 30000ms exceeded.
       ERROR: select_option failed: Element is not a <select> element

The driver opens the panel, the `select_t` tool exists, actuating it fails, and
the run falls back to putting the values in a request URL -- which the class
verifier correctly rejects (`prefs_in_request_url`). So C17c's long-standing
"premature termination" label was wrong twice over: it is neither a clause defect
nor a panel-opening defect. It is a broken actuator.

`_select_option` (`action_executor.py:5804`) builds its fallback selector from
`meta["target_name"]`, which is the AXTree's **computed accessible name** -- the
text of the associated `<label>`, e.g. "Results per page" -- and splices it into
a DOM-ATTRIBUTE probe:

    f'select[name*="{target}"], select[id*="{target}"]'   ->  select[name*="Results per page"]

MEASURED: that matches nothing on the real page (the DOM attribute is `name="t"`).

⚠ THIS EXACT MISTAKE IS DOCUMENTED AND ALREADY FIXED ONE FUNCTION AWAY.
`head4_schema._input_selector`'s docstring says it at length: "`name` here is the
AXTree's *computed accessible name* ... NOT the literal HTML `name`/`id`
attribute value ... Probing `input[name*="Full Name:"]` from the accessible name
can therefore never match the real DOM attribute". That function stopped doing
it; this one still did.

⚠ AND THE NO-TARGET CASE IS WORSE THAN A MISS. With no target at all the
fallback was the bare selector `"select"`, which matches the FIRST `<select>` in
the document -- so a run with no identity would silently set a completely
different dropdown and report success. Silently setting the wrong control is the
worst outcome available; failing to find one is merely a failure.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from hydra_aci.action_executor import ActionExecutor


class _Camouflage:
    """Records the selector H5 was asked to actuate."""

    def __init__(self) -> None:
        self.selector: Any = None
        self.value: Any = None

    async def human_select_option(self, page, selector, value):
        self.selector = selector
        self.value = value
        return ["ok"]


def _run(meta: Dict[str, Any], arguments: Dict[str, Any]):
    import asyncio

    cam = _Camouflage()
    meta = {**meta, "_camouflage": cam}
    result = asyncio.get_event_loop().run_until_complete(
        ActionExecutor(sdk=None)._select_option(object(), meta, arguments)
    )
    return result, cam


@pytest.mark.asyncio
async def test_the_compiled_selector_is_used_unchanged() -> None:
    """THE BOUND, and the common path: when H4 compiled a real selector it wins."""
    cam = _Camouflage()
    meta = {"selector": 'select[name="t"]', "target_name": "Results per page", "_camouflage": cam}

    result = await ActionExecutor(sdk=None)._select_option(object(), meta, {"value": "20 results"})

    assert result["success"] is True
    assert cam.selector == 'select[name="t"]'
    assert cam.value == "20 results"


@pytest.mark.asyncio
async def test_an_explicit_selector_argument_still_wins() -> None:
    cam = _Camouflage()
    meta = {"selector": 'select[name="t"]', "_camouflage": cam}

    await ActionExecutor(sdk=None)._select_option(object(), meta, {"value": "x", "selector": "#other"})

    assert cam.selector == "#other"


@pytest.mark.asyncio
async def test_the_accessible_name_is_never_spliced_into_a_dom_probe() -> None:
    """THE DEFECT: 'Results per page' is label text, not a name/id attribute."""
    cam = _Camouflage()
    meta = {"target_name": "Results per page", "_camouflage": cam}

    await ActionExecutor(sdk=None)._select_option(object(), meta, {"value": "20 results"})

    assert "Results per page" not in str(cam.selector or ""), cam.selector


@pytest.mark.asyncio
async def test_the_dom_identity_is_used_when_there_is_no_compiled_selector() -> None:
    """H4 threads the real DOM id through `dom_identity`; that is a genuine
    identity and must be preferred over any guess."""
    cam = _Camouflage()
    meta = {"target_name": "Set Location", "dom_identity": {"id": "arc"}, "_camouflage": cam}

    result = await ActionExecutor(sdk=None)._select_option(object(), meta, {"value": "UK"})

    assert result["success"] is True
    assert "arc" in str(cam.selector), cam.selector


@pytest.mark.asyncio
async def test_with_no_identity_at_all_it_refuses_instead_of_guessing() -> None:
    """THE WORST CASE. A bare `"select"` matches the FIRST dropdown on the page,
    so a run with no identity silently set an unrelated control and reported
    success. Refusing is the honest outcome."""
    cam = _Camouflage()
    meta = {"_camouflage": cam}

    result = await ActionExecutor(sdk=None)._select_option(object(), meta, {"value": "20"})

    assert result["success"] is False, result
    assert cam.selector is None, f"H5 was asked to actuate {cam.selector!r}"
    assert "identify" in str(result.get("error", "")).lower(), result


@pytest.mark.asyncio
async def test_the_refusal_names_what_would_fix_it() -> None:
    """A refusal a driver cannot act on is a dead end; name the field tools."""
    meta = {"_camouflage": _Camouflage()}

    result = await ActionExecutor(sdk=None)._select_option(object(), meta, {"value": "20"})

    assert "selector" in str(result.get("error", "")).lower(), result
