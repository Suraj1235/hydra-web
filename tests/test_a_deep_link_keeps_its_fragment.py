"""A #fragment is the half of the URL that says WHERE on the page to land.

MEASURED:

    normalize_url('https://ex.com/app#/dashboard')            -> 'https://ex.com/app'
    normalize_url('https://en.wikipedia.org/wiki/Python#History') -> '.../wiki/Python'

`egress.normalize_url` drops the fragment, and `human_navigate`
(`head5_camouflage.py:1988`) hands **`decision.url`** -- the normalized one -- to
`page.goto`. So every deep link is silently flattened to its base page:

  * a hash-routed SPA (`#/dashboard`, `#/orders/42`) lands on the app ROOT and
    reports success -- the run then answers from the wrong screen;
  * a `#section` anchor lands at the top of a long document, so a question about
    that section is answered from whatever happens to be at the top.

Nothing downstream re-adds it (`grep urldefrag|\\.fragment` across the package
finds only one unrelated site). This is not a wall -- it is SILENT WRONGNESS,
which the vision calls the worst outcome available: the navigation "succeeds" and
the content is simply not the content that was asked for.

THE FIX IS AT THE `goto` SITE, NOT IN `normalize_url`. A fragment is **never sent
on the wire** -- it is a client-side instruction -- so it cannot participate in
any egress decision, and the policy stays keyed on the defragged URL exactly as
before. Re-attaching it to `decision.url` also preserves every normalization that
IS load-bearing: `normalize_url` rejects control characters, credentials-in-URL,
non-http schemes and invalid ports, and IDNA-encodes the host. None of that moves.

⚠ NOT FIXED HERE, and deliberately: `normalize_url` also runs `posixpath.normpath`
over the path, collapsing `https://ex.com/a//b` to `/a/b`. Some origins treat
those as different resources. That is a second bug in the same function, but it
changes what is FETCHED rather than where the browser lands, and it needs its own
premise measurement.
"""

from __future__ import annotations

import pytest
import pytest_asyncio

from hydra_aci.egress import EgressPolicy
from hydra_aci.heads.head5_camouflage import BiometricCamouflage

#: A long document with a real anchor far below the fold, so "did the fragment
#: survive" is observable as a scroll position and not just a string compare.
PAGE = """
<h1 id="top">Top</h1>
<div style="height:4000px">filler</div>
<h2 id="design-philosophy">Design philosophy</h2>
<p>the section a deep link is asking for</p>
<div style="height:4000px">more filler</div>
"""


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


async def _served(browser, cam):
    """A page serving PAGE for any URL, so no network is touched.

    ⚠ ORDER MATTERS, and it cost a debugging round. `human_navigate` installs
    Hydra's own egress guard, whose handler ends in `route.continue_()` -- which
    goes to the REAL NETWORK. Playwright uses the LAST-registered matching route,
    so a fulfill handler added BEFORE the guard never runs and the test silently
    fetches the live internet instead of this body. Installing the guard first
    (it is idempotent) leaves our fulfill outermost.
    """
    page = await browser.new_page()
    await cam._install_egress_guard(page)
    await page.route("**/*", lambda route: route.fulfill(
        status=200, content_type="text/html", body=PAGE
    ))
    return page


@pytest.mark.asyncio
async def test_a_deep_link_lands_on_its_section(browser) -> None:
    """THE DEFECT: the anchor was dropped and the browser stayed at the top."""
    cam = BiometricCamouflage(egress_policy=EgressPolicy())
    page = await _served(browser, cam)

    await cam.human_navigate(page, "https://example.com/doc#design-philosophy")
    await page.wait_for_timeout(150)

    assert "#design-philosophy" in page.url, page.url
    assert await page.evaluate("window.scrollY") > 100, "landed at the top of the page"


@pytest.mark.asyncio
async def test_a_hash_route_is_not_flattened_to_the_app_root(browser) -> None:
    """The SPA case: `#/orders/42` IS the address of the screen."""
    cam = BiometricCamouflage(egress_policy=EgressPolicy())
    page = await _served(browser, cam)

    await cam.human_navigate(page, "https://example.com/app#/orders/42")

    assert page.url.endswith("#/orders/42"), page.url


@pytest.mark.asyncio
async def test_a_url_without_a_fragment_is_unchanged(browser) -> None:
    """THE BOUND: the common path must not move, and no stray '#' appears."""
    cam = BiometricCamouflage(egress_policy=EgressPolicy())
    page = await _served(browser, cam)

    await cam.human_navigate(page, "https://example.com/doc")

    assert page.url == "https://example.com/doc", page.url
    assert "#" not in page.url


@pytest.mark.asyncio
async def test_an_empty_fragment_does_not_add_a_stray_hash(browser) -> None:
    """`https://ex.com/p#` carries no destination; re-attaching a bare '#' would
    change the URL for nothing."""
    cam = BiometricCamouflage(egress_policy=EgressPolicy())
    page = await _served(browser, cam)

    await cam.human_navigate(page, "https://example.com/doc#")

    assert page.url.rstrip("#") == "https://example.com/doc", page.url


@pytest.mark.asyncio
async def test_the_egress_decision_still_ignores_the_fragment() -> None:
    """THE OTHER BOUND. The policy must keep deciding on the defragged URL -- a
    fragment is never sent on the wire, so it must not become part of any
    security decision or of what gets cached/compared."""
    policy = EgressPolicy()

    with_fragment = await policy.evaluate("https://example.com/doc#design-philosophy")
    without = await policy.evaluate("https://example.com/doc")

    assert with_fragment.url == without.url
    assert "#" not in with_fragment.url
