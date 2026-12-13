"""When submit_form falls back to the parameter name, it must use a human label.

MEASURED LIVE through the real execution path on
`https://www.selenium.dev/selenium/web/web-form.html`:

    submit_form_submit {text_input, password, textarea}
      -> success: False
         "Unresolved field(s): text_input.
          These field(s) ARE already entered: password, [REDACTED]"

The chain, measured end to end rather than guessed (two earlier hypotheses were
REFUTED on the way, and both refutations are recorded here so nobody re-walks them):

  * ⛔ NOT the resolver. `_resolve_form_input` was measured against the REAL page
    and resolves the human label correctly:
        'Text input' -> INPUT[name=my-text]      'Password' -> INPUT[name=my-password]
  * ⛔ NOT the multi-word attribute selector on its own. On a simple DOM every
    multi-word label already resolves through the `adaptive_locate` fallback.
  * ✅ THE ACTUAL CAUSE: `form_fields` is EMPTY in the live execution metadata
    (measured: `form_fields count: 0` off the real binding), so `_submit_form`'s
    `by_param` map is empty and this line falls through to the raw key:

        target = str(field.get("target") or field.get("placeholder") or key)

    `key` is the compiled PARAMETER name -- `text_input`, `customer_name`,
    `e_mail_address` -- a snake_case identifier, not anything a page displays.
    So the resolver is handed a string the DOM never contains.

The two fields that "worked" worked BY LUCK: `password` is a substring of
`my-password` and `textarea` of `my-textarea`. `text_input` is a substring of
nothing. Same shape recorded on httpbin, where `customer_name` and
`e_mail_address` failed while `telephone` did not.

THE FIX: when falling back to the parameter name, restore it to the human form
(`text_input` -> `text input`) so the resolver receives what the page actually
shows. The parameter name is DERIVED from the label by
`head2_compiler._parameter_name`, so this reverses a transformation Hydra itself
applied -- it is not a new guess about the page.

⚠ THE FALLBACK IS THE ONLY THING THAT MOVES. When `form_fields` DOES carry a
`target`, that wins exactly as before, and a test pins it -- otherwise this would
quietly override real compiler provenance with a reconstruction.

⚠ SEPARATELY UNFIXED, and worth its own unit: `form_fields` should not be empty
in the first place. `head2_compiler.py:1892` attaches it at compile time, yet the
live binding carries none, and recompiling the session's stored axtree produces
no `submit_form` tool at all -- so the mounted tool came from a different compile
pass. That is a provenance bug behind this one; this change makes the fallback
correct, it does not make the fallback unnecessary.
"""

from __future__ import annotations

import pytest
import pytest_asyncio

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.heads.head5_camouflage import BiometricCamouflage

#: selenium.dev's web-form shape: the visible label and the DOM attribute do not
#: share a token boundary, which is the ordinary shape of a real form.
#: `onsubmit="return false"` keeps the submit CLICK real while stopping the
#: navigation, so the filled values are still readable afterwards. Without it the
#: page navigates away and every assertion reads a detached DOM.
PAGE = """
<form onsubmit="return false">
  <label for="my-text-id">Text input</label>
  <input type="text" id="my-text-id" name="my-text">

  <label for="my-password-id">Password</label>
  <input type="password" id="my-password-id" name="my-password">

  <label for="fname">First name</label>
  <input type="text" id="fname" name="fname">

  <label for="lname">Last name</label>
  <input type="text" id="lname" name="lname">

  <label for="cust">Customer name</label>
  <input type="text" id="cust" name="custname">

  <input type="submit" value="Submit">
</form>
"""


async def _page(browser):
    page = await browser.new_page()
    await page.set_content(PAGE)
    await page.wait_for_timeout(120)
    return page


@pytest_asyncio.fixture()
async def browser():
    playwright_api = pytest.importorskip("playwright.async_api")
    playwright = await playwright_api.async_playwright().start()
    try:
        chromium = await playwright.chromium.launch(headless=True)
    except Exception as exc:  # pragma: no cover - no browser on this machine
        await playwright.stop()
        pytest.skip(f"chromium unavailable: {exc}")
    try:
        yield chromium
    finally:
        await chromium.close()
        await playwright.stop()


def _meta(**over):
    """A compiled submit_form tool whose `form_fields` is empty -- the live shape.

    `_camouflage` is supplied directly because `_submit_form` otherwise builds one
    through the SDK (`self._get_camouflage`), which this executor does not have.
    """
    meta = {
        "action": "submit_form",
        "role": "form",
        "form_fields": [],
        "submit_button": "Submit",
        "_camouflage": BiometricCamouflage(),
    }
    meta.update(over)
    return meta


async def _value_of(page, name: str) -> str:
    return await page.eval_on_selector(f'[name="{name}"]', "el => el.value")


@pytest.mark.asyncio
async def test_a_snake_case_param_still_finds_its_field(browser) -> None:
    """THE DEFECT: `text_input` reached the resolver verbatim and matched nothing."""
    page = await _page(browser)
    executor = ActionExecutor(sdk=None)

    result = await executor._submit_form(page, _meta(), {"text_input": "hydra-probe"}, "s")

    assert result.get("success") is True, result.get("error")
    assert await _value_of(page, "my-text") == "hydra-probe"


@pytest.mark.asyncio
async def test_the_httpbin_shape_resolves_too(browser) -> None:
    """`customer_name` -> "Customer name" -> `custname`: the field that failed live."""
    page = await _page(browser)
    executor = ActionExecutor(sdk=None)

    result = await executor._submit_form(page, _meta(), {"customer_name": "Ada Lovelace"}, "s")

    assert result.get("success") is True, result.get("error")
    assert await _value_of(page, "custname") == "Ada Lovelace"


@pytest.mark.asyncio
async def test_a_param_that_already_worked_by_luck_still_works(browser) -> None:
    """THE BOUND. `password` matched `my-password` by substring before this
    change and must keep resolving -- to the SAME element."""
    page = await _page(browser)
    executor = ActionExecutor(sdk=None)

    result = await executor._submit_form(page, _meta(), {"password": "pw12345"}, "s")

    assert result.get("success") is True, result.get("error")
    assert await _value_of(page, "my-password") == "pw12345"


@pytest.mark.asyncio
async def test_compiler_provenance_still_wins_over_the_reconstruction(browser) -> None:
    """THE OTHER BOUND, and the one that matters most: when `form_fields` DOES
    carry a target, it must win. Overriding real provenance with a guess would
    make this change a regression on every correctly-compiled form."""
    page = await _page(browser)
    executor = ActionExecutor(sdk=None)
    meta = _meta(form_fields=[{"param": "anything", "target": "Last name", "role": "textbox"}])

    result = await executor._submit_form(page, meta, {"anything": "Hopper"}, "s")

    assert result.get("success") is True, result.get("error")
    assert await _value_of(page, "lname") == "Hopper"
    assert await _value_of(page, "fname") == ""


@pytest.mark.asyncio
async def test_two_similar_labels_are_not_confused(browser) -> None:
    """"First name" and "Last name" share the token "name". De-slugging must not
    blur them -- writing into the wrong box is worse than not finding one."""
    page = await _page(browser)
    executor = ActionExecutor(sdk=None)

    await executor._submit_form(page, _meta(), {"first_name": "Grace"}, "s")

    assert await _value_of(page, "fname") == "Grace"
    assert await _value_of(page, "lname") == ""


@pytest.mark.asyncio
async def test_a_param_matching_nothing_still_resolves_to_nothing(browser) -> None:
    """De-slugging adds a new way to MATCH, so the no-match contract is re-pinned:
    handing back some element for a field the page lacks is how a caller writes
    into the wrong box."""
    page = await _page(browser)
    element = await ActionExecutor(sdk=None)._resolve_form_input(
        page, "zzz no such field anywhere", "", BiometricCamouflage()
    )

    assert element is None
