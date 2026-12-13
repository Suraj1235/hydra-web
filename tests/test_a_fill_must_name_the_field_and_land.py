"""SW-iframe-nameblind: a match must NAME the requested field, and a write must LAND.

MEASURED PREMISE (real Chromium, headless, live on
https://www.w3schools.com/html/tryit.asp?filename=tryhtml_form_submit, through
Hydra's own executor)::

    _resolve_form_input('zzz-no-such-field-anywhere', role='')
        -> INPUT#code[name=code,type=hidden,hidden=true]
    _fill_resolved_element(that element, 'HYDRA-PROBE')
        -> True   value '' -> ''

Two independent silent-wrongness defects, chained:

1. NAME-BLIND RESOLUTION. ``_resolve_form_input`` calls ``adaptive_locate`` with
   ``role or "input"``, and the scorer awarded ``+20`` for a matching ROLE on
   top of a name score of ZERO -- and ``score > highestScore`` (0) accepts it.
   So EVERY ``<input>`` on the page was a candidate for EVERY target name, and
   the first one in document order won: on w3schools a hidden ``input#code``
   the caller never asked for. The same hole makes an EMPTY target name match
   everything (``text.includes('')`` is always true, ``+50``), so a nameless
   click resolved to whatever control came first. The frame sweep that fixed
   FORM-23 inherits this: a child frame's first input answers a question about
   a field that exists nowhere.

2. AN UNVERIFIED WRITE. ``_fill_resolved_element``'s text branch returned
   ``True`` as soon as ``human_type``/``human_replace`` did not RAISE. Typing
   into a hidden input raises nothing and writes nothing, so the executor
   reported a completed type over an empty field -- ``success: True`` with no
   value anywhere. The native-value branch already reads the widget back; the
   text branch did not.

The fix: (1) the role bonus is a TIE-BREAK on a name match, never a match on
its own, and an empty target names nothing; (2) the text branch verifies
through the SAME post-condition read-back the executor already uses to grade a
typed value (``JS_HANDLE_TEXT_CONTAINS``), and a write that demonstrably did not
happen returns False with a reason.
"""
from __future__ import annotations

import pytest
import pytest_asyncio

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.heads.head5_camouflage import BiometricCamouflage

#: The shape measured live on w3schools: a hidden ``input#code`` the page keeps
#: for its own bookkeeping, a real named field, and a field that lives ONLY
#: inside a child document (the FORM-23 capability).
PAGE = """
<input type="hidden" id="code" name="code">
<form>
  <label for="fname">First name:</label>
  <input type="text" id="fname" name="fname">
  <input type="submit" value="Submit">
</form>
<iframe srcdoc='<textarea name="comment" aria-label="comment"></textarea>'></iframe>
"""


async def _page(browser):
    page = await browser.new_page()
    await page.set_content(PAGE)
    # let the child document commit before any sweep looks at it
    await page.wait_for_timeout(200)
    return page


@pytest_asyncio.fixture()
async def browser():
    playwright_api = pytest.importorskip("playwright.async_api")
    try:
        playwright = await playwright_api.async_playwright().start()
        chromium = await playwright.chromium.launch(headless=True)
    except Exception as exc:  # pragma: no cover - optional browser binary
        pytest.skip(f"Playwright Chromium is not provisioned: {exc}")
    try:
        yield chromium
    finally:
        await chromium.close()
        await playwright.stop()


async def _describe(element):
    if element is None:
        return "None"
    return await element.evaluate(
        "el => el.tagName + '#' + (el.id || '') + '[name=' + (el.name || '') + ']'"
    )


# --- (1) a match must NAME the requested field ------------------------------


@pytest.mark.asyncio
async def test_a_field_name_that_matches_nothing_resolves_to_nothing(browser):
    """The live defect verbatim: the executor's form path handed back a hidden
    input for a field name present nowhere on the page."""
    page = await _page(browser)
    executor = ActionExecutor(sdk=None)

    element = await executor._resolve_form_input(
        page, "zzz-no-such-field-anywhere", "", BiometricCamouflage()
    )

    assert element is None, (
        "a field name matching nothing resolved to "
        f"{await _describe(element)} -- the caller would write into it"
    )


@pytest.mark.asyncio
async def test_the_role_bonus_alone_never_selects_an_element(browser):
    """+20 for a matching role must be a TIE-BREAK on a name match, not a match."""
    page = await _page(browser)
    camouflage = BiometricCamouflage()

    miss = await camouflage.adaptive_locate(page, "zzz-no-such-field-anywhere", "input")
    assert miss is None, f"role alone selected {await _describe(miss)}"

    hit = await camouflage.adaptive_locate(page, "First name", "input")
    assert hit is not None, "the role bonus fix broke a genuine name match"
    assert await _describe(hit) == "INPUT#fname[name=fname]"


@pytest.mark.asyncio
async def test_an_empty_target_name_matches_nothing(browser):
    """An empty target names no field, so it can select none. It used to select
    the first control on the page (every text ``includes('')``)."""
    page = await _page(browser)
    camouflage = BiometricCamouflage()

    for role in ("", "input", "button"):
        found = await camouflage.adaptive_locate(page, "", role)
        assert found is None, (
            f"an empty target name with role {role!r} selected "
            f"{await _describe(found)}"
        )


@pytest.mark.asyncio
async def test_a_field_that_lives_only_in_a_child_frame_is_still_found(browser):
    """FORM-23 non-regression: the frame sweep must survive the name gate."""
    page = await _page(browser)

    found = await BiometricCamouflage().adaptive_locate(page, "comment", "textbox")

    assert found is not None, "a field inside an iframe became unreachable again"
    assert await _describe(found) == "TEXTAREA#[name=comment]"


# --- (2) a write must LAND --------------------------------------------------


@pytest.mark.asyncio
async def test_a_write_that_did_not_land_is_reported_as_a_failure(browser):
    """Typing into a hidden input raises nothing and writes nothing. Returning
    True over that is the mission's worst outcome: a confident wrong answer."""
    page = await _page(browser)
    executor = ActionExecutor(sdk=None)
    hidden = await page.query_selector("#code")

    ok = await executor._fill_resolved_element(hidden, "HYDRA-PROBE", BiometricCamouflage())

    assert await hidden.evaluate("el => el.value") == "", "premise changed: the write landed"
    assert ok is False, "a write that wrote nothing was reported as a success"


@pytest.mark.asyncio
async def test_a_visible_text_field_still_reports_the_write_it_made(browser):
    """Regression guard: verification must not turn working writes into failures."""
    page = await _page(browser)
    executor = ActionExecutor(sdk=None)
    field = await page.query_selector("#fname")

    ok = await executor._fill_resolved_element(field, "Hydra", BiometricCamouflage())

    assert ok is True
    assert await field.evaluate("el => el.value") == "Hydra"


@pytest.mark.asyncio
async def test_a_field_that_transforms_the_written_value_still_counts_as_landed(browser):
    """A maxlength truncation / input mask rewrites what we typed. Something DID
    land, so it is a success -- demanding verbatim equality would be the mirror
    error of the silent wrongness this check exists to stop."""
    page = await _page(browser)
    await page.evaluate(
        "() => { const i = document.querySelector('#fname');"
        " i.maxLength = 3;"
        " i.addEventListener('input', () => { i.value = i.value.toUpperCase(); }); }"
    )
    executor = ActionExecutor(sdk=None)
    field = await page.query_selector("#fname")

    ok = await executor._fill_resolved_element(field, "hydra", BiometricCamouflage())

    landed = await field.evaluate("el => el.value")
    assert landed and landed != "hydra", f"premise changed: field holds {landed!r}"
    assert ok is True, f"a transformed-but-landed write ({landed!r}) was called a failure"
