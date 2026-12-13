"""A control recovered by DOM enrichment must carry the identity it was found by.

MEASURED on https://www.mojeek.com/preferences, after opening the tab through
Hydra and recompiling:

    select_imgpr  sel='input[name="imgpr"], textarea[name="imgpr"], select[name="imgpr"]'
    select_t      sel='[data-hydra-in="3"]'

`data-hydra-in` is an attribute `_DOM_INPUTS_JS` WRITES onto the live document to
give a control a handle when it has no `id`. It is unique and it resolves -- while
that document lives. It does not exist in the next one, so any tool compiled from
it is dead after a navigation, and C17c navigates back to the preferences page
mid-run.

THE IDENTITY WAS IN HAND AND THROWN AWAY. The JS reads `el.id` to build the
selector, and every one of these elements has a DOM `name`, but the record it
returns carries neither:

    out.push({selector, name, tag, input_type, accept, multiple, autocomplete,
              required, form_name, submit_name, ordinal})

...and its `name` is `nameOf(el)` -- the ACCESSIBLE name (label text), not the
attribute. So `_input_selector`, which builds the durable
`select[name="t"]` probe from `dom_name`/`dom_id`, never received either and had
nothing to build from.

⚠ THE BOUND, and it is why this is threaded rather than the stamp removed: a
control with NEITHER a DOM name nor an id -- a bare `contenteditable` div -- can
only be found by the stamp. That is the case the stamp exists for and it keeps it.

⚠ A REFUTED PREDICTION IS RECORDED IN `hydra-stamped-selectors-die-on-navigation`:
fixing this at H4 (prefer the derived selector over the hint) is INERT, because
until this change no enriched node ever carried a DOM identity to prefer. The fix
has to be here, upstream.
"""

from __future__ import annotations

import pytest
import pytest_asyncio

from hydra_aci.heads.head2_compiler import AXTreeCompiler

PAGE = """
<select name="t"><option>10</option><option>20</option></select>
<input name="q" type="text">
<input id="tagged" name="withid" type="text">
<div contenteditable="true" style="width:200px;height:60px">editor</div>
"""


@pytest_asyncio.fixture()
async def page():
    playwright_api = pytest.importorskip("playwright.async_api")
    playwright = await playwright_api.async_playwright().start()
    try:
        browser = await playwright.chromium.launch(headless=True)
    except Exception as exc:  # pragma: no cover - no browser here
        await playwright.stop()
        pytest.skip(f"chromium unavailable: {exc}")
    pg = await browser.new_page()
    await pg.set_content(PAGE)
    await pg.wait_for_timeout(120)
    try:
        yield pg
    finally:
        await browser.close()
        await playwright.stop()


async def _rows(pg):
    return await pg.evaluate(AXTreeCompiler._DOM_INPUTS_JS)


def _row(rows, dom_name: str):
    return next(r for r in rows if (r.get("dom_name") or "") == dom_name)


@pytest.mark.asyncio
async def test_the_enrichment_returns_the_dom_name(page) -> None:
    """THE DEFECT: the JS had `el.name` and did not hand it back."""
    rows = await _rows(page)

    assert any((r.get("dom_name") or "") == "t" for r in rows), rows


@pytest.mark.asyncio
async def test_the_enrichment_returns_the_dom_id_when_there_is_one(page) -> None:
    rows = await _rows(page)

    assert _row(rows, "withid").get("dom_id") == "tagged", rows


@pytest.mark.asyncio
async def test_the_accessible_name_is_still_reported_separately(page) -> None:
    """THE BOUND. `name` is the ACCESSIBLE name and a lot depends on it -- the
    DOM attribute is additional, never a replacement."""
    rows = await _rows(page)

    assert "name" in _row(rows, "t"), _row(rows, "t")


@pytest.mark.asyncio
async def test_a_control_with_no_dom_identity_still_gets_a_stamp(page) -> None:
    """THE OTHER BOUND: the contenteditable has neither a name nor an id, and the
    stamped handle is the only thing that can find it."""
    rows = await _rows(page)
    stamped = [r for r in rows if "data-hydra-in" in str(r.get("selector") or "")]

    assert stamped, rows


@pytest.mark.asyncio
async def test_the_selector_still_resolves(page) -> None:
    """Whatever identity is chosen, it must find the element."""
    rows = await _rows(page)
    for row in rows:
        found = await page.query_selector(row["selector"])
        assert found is not None, row["selector"]
