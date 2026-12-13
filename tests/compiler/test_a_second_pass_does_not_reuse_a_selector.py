"""A control revealed later must not be handed a selector that already belongs
to another control.

MEASURED LIVE on https://www.mojeek.com/preferences, running the real enrichment
JS twice with a tab opened in between:

    pass 1:  INPUT:q -> "0"   SELECT:theme -> "1"   SELECT:hp -> "2"
    pass 2:  SELECT:t -> "0"        <-- collides with INPUT:q

    COLLIDING data-hydra-in values:
      ['0', ['INPUT:q',       'SELECT:t']]
      ['1', ['SELECT:theme',  'INPUT:date']]
      ['2', ['SELECT:hp',     'INPUT:cdate']]
      ['3', ['INPUT:autocomp','INPUT:size']]

EVERY value collides. The counter is declared `let i = 0` INSIDE the enrichment
function, so it restarts on every pass, while `data-hydra-in` attributes from the
previous pass persist on the DOM. Any element first seen on a later pass is
therefore stamped with a number an earlier element already owns, and
`[data-hydra-in="0"]` resolves to whichever comes FIRST in document order.

That is not a corner case: it fires on every page that reveals controls after an
interaction -- tabs, accordions, "show more", SPA route changes, late-hydrated
forms. The compiled tool then points at an unrelated element.

THE MEASURED CONSEQUENCE, on the C17c board class:

    select_t  selector='[data-hydra-in="0"]'
    ERROR: select_option failed: Page.select_option: Error: Element is not a <select> element

`[data-hydra-in="0"]` was the search box. The run then fell back to putting the
values in a request URL, which the class verifier correctly rejects. So C17c is a
broken selector, not the "premature termination" it was filed under for months.

⚠ WORSE THAN A FAILED SELECT. `select_option` fails loudly because a <select> is
type-checked by Playwright. A `type` action pointed at the wrong element by the
same collision would succeed and put the user's text in the wrong field --
silent wrongness, which the vision calls the worst outcome available.

⚠ THE BOUND: an element already stamped keeps its value. The attribute is
deliberately idempotent so a tool compiled on an earlier pass keeps working; a
fix that re-numbered everything would invalidate every previously compiled tool.
"""

from __future__ import annotations

import pytest
import pytest_asyncio

from hydra_aci.heads.head2_compiler import AXTreeCompiler

#: Two controls, plus one that only appears when the checkbox-driven panel opens
#: -- the CSS-tab shape mojeek uses, reduced to its essentials.
PAGE = """
<input name="q">
<select name="theme"><option>Light</option></select>
<input type="checkbox" id="tab" hidden>
<label for="tab">Open</label>
<div id="panel"><select name="t"><option>10</option><option>20</option></select></div>
<style>#panel{display:none} #tab:checked ~ #panel{display:block}</style>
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


async def _collisions(pg) -> list:
    return await pg.evaluate(
        """() => {
            const m = {};
            for (const el of document.querySelectorAll('[data-hydra-in]')) {
                const v = el.getAttribute('data-hydra-in');
                (m[v] = m[v] || []).push(el.tagName + ':' + (el.getAttribute('name') || ''));
            }
            return Object.entries(m).filter(([, els]) => els.length > 1);
        }"""
    )


@pytest.mark.asyncio
async def test_a_control_revealed_later_gets_its_own_selector(page) -> None:
    """THE DEFECT: the counter restarts, so pass 2 reuses pass 1's numbers."""
    await page.evaluate(AXTreeCompiler._DOM_INPUTS_JS)
    await page.click("label[for='tab']")
    await page.wait_for_timeout(120)
    await page.evaluate(AXTreeCompiler._DOM_INPUTS_JS)

    assert await _collisions(page) == [], await _collisions(page)


@pytest.mark.asyncio
async def test_the_revealed_selector_resolves_to_that_element(page) -> None:
    """The consequence, stated as the thing a caller depends on."""
    await page.evaluate(AXTreeCompiler._DOM_INPUTS_JS)
    await page.click("label[for='tab']")
    await page.wait_for_timeout(120)
    rows = await page.evaluate(AXTreeCompiler._DOM_INPUTS_JS)

    row = next(r for r in rows if "t" == (r.get("dom_name") or r.get("name") or "").strip() or
               str(r.get("selector", "")) and r.get("dom_name") == "t")
    tag = await page.eval_on_selector(row["selector"], "el => el.tagName")
    assert tag == "SELECT", f"{row['selector']} resolved to {tag}"


@pytest.mark.asyncio
async def test_an_already_stamped_element_keeps_its_value(page) -> None:
    """THE BOUND. The attribute is idempotent on purpose: a tool compiled on an
    earlier pass must keep working, so a fix may not re-number what exists."""
    await page.evaluate(AXTreeCompiler._DOM_INPUTS_JS)
    before = await page.eval_on_selector("input[name='q']", "el => el.getAttribute('data-hydra-in')")

    await page.click("label[for='tab']")
    await page.wait_for_timeout(120)
    await page.evaluate(AXTreeCompiler._DOM_INPUTS_JS)
    after = await page.eval_on_selector("input[name='q']", "el => el.getAttribute('data-hydra-in')")

    assert before == after, f"{before!r} -> {after!r}"


@pytest.mark.asyncio
async def test_a_single_pass_is_unchanged(page) -> None:
    """The common path: one pass on a static page still numbers from scratch."""
    rows = await page.evaluate(AXTreeCompiler._DOM_INPUTS_JS)

    assert rows, "the enrichment found no named inputs at all"
    assert await _collisions(page) == []
