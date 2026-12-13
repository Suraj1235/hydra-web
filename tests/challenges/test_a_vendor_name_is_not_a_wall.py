"""A vendor's NAME in the page source must never manufacture an anti-bot wall.

THE DEFECT
----------
``_SNAPSHOT_JS`` hardened three challenge families against "mere presence"
(reCAPTCHA, hCaptcha, Turnstile) and left five detected by a bare SOURCE
SUBSTRING with no visibility gate::

    add('arkose',     ... || /arkoselabs|funcaptcha/i.test(scripts + html));
    add('geetest-v4', /initGeetest4|geetest\\/v4/i.test(html + scripts));
    add('geetest-v3', /initGeetest|geetest/i.test(html + scripts));
    add('aws-waf',    /awswaf|captcha\\.aws|token\\.awswaf/i.test(html + scripts));
    add('datadome',   /datadome|captcha-delivery\\.com/i.test(html + scripts));

``html`` is ~500 KB of ``documentElement.innerHTML`` plus every ``<script src>``
and ~250 KB of inline script. So a page that merely CARRIES a vendor's
background tag -- ``<script src="https://js.datadome.co/tags.js">``, shipped on
pages that serve a full 200 -- is reported as a blocking challenge, and so is
any page that merely MENTIONS the vendor (a consent-manager vendor list, a
privacy policy, a blog post). ``cloudflare-managed`` additionally matched the
body text "just a moment", which is ordinary English.

Why that is unrecoverable: a blocking kind is ``success: False``; during mount
it raises ``BrowserNavigationError``, and inside a run the checkpoint drops its
CLEAR cache and re-detects the same substring on the same page at the NEXT
action's pre-action check -- including ``navigate``'s own. The session cannot
navigate away from the page that trapped it, and none of these five has an
auto-solver (the auto-solve set is ``{recaptcha, hcaptcha, turnstile}``).

PREDICTION (written before the fix)
-----------------------------------
Observable: ``ChallengeDetector().describe(page)`` on a real headless Chromium
page built with ``set_content`` (no network -- every request is routed).

Wall -> clear (these FAIL before the fix):
  1. content page + the DataDome background tag        DATADOME           -> None
  2. prose naming DataDome / AWS WAF / Arkose / GeeTest ARKOSE            -> None
  3. article whose copy says "Just a moment"            CLOUDFLARE_MANAGED -> None
  4. a ``display:none`` 3-D Secure ACS frame            THREE_DS          -> None

THE BOUND THAT MUST NOT MOVE (these PASS before AND after -- weakening real
challenge detection would trade one silent wrongness for another):
  5. a visible ``captcha-delivery.com`` challenge frame           -> DATADOME
  6. a top-level document served from ``captcha-delivery.com``    -> DATADOME
  7. a visible ``arkoselabs`` challenge frame                     -> ARKOSE
  8. an AWS WAF jsapi + a visible ``#captcha-container``          -> AWS_WAF
  9. a visible GeeTest panel (v3) / v4 panel                      -> GEETEST_V3/V4
 10. ``window._cf_chl_opt`` (only the challenge platform sets it) -> CLOUDFLARE_MANAGED
 11. a rendered 3-D Secure ACS frame                              -> THREE_DS

REFUTED IF: case 1 already returns ``None`` before the change (something else
already gates it), or any of cases 5-11 returns ``None`` after it.
"""
from __future__ import annotations

from typing import Any

import pytest
import pytest_asyncio

from hydra_aci.challenges.detector import ChallengeDetector
from hydra_aci.challenges.models import ChallengeKind


async def _offline_page(browser: Any):
    """A page whose every subresource request is aborted -- no egress at all.

    ``document.scripts`` still contains a ``<script src>`` element whether or
    not the script ever loads, which is exactly the "background tag is present"
    condition under test.
    """
    page = await (await browser.new_context()).new_page()

    async def _abort(route):
        await route.abort()

    await page.route("**/*", _abort)
    return page


async def _set(page: Any, body: str) -> None:
    await page.set_content(body, wait_until="domcontentloaded")


@pytest_asyncio.fixture
async def browser():
    playwright_api = pytest.importorskip("playwright.async_api")
    try:
        playwright = await playwright_api.async_playwright().start()
        instance = await playwright.chromium.launch(headless=True)
    except Exception as exc:  # pragma: no cover - optional browser binary
        pytest.skip(f"Playwright Chromium is not provisioned: {exc}")
    try:
        yield instance
    finally:
        await instance.close()
        await playwright.stop()


# --------------------------------------------------------------------------
# Wall -> clear: a NAME is not a wall.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_datadome_background_tag_is_not_a_wall(browser) -> None:
    """DataDome's tag ships on pages that serve us a full 200 with content."""
    page = await _offline_page(browser)
    await _set(
        page,
        '<script src="https://js.datadome.co/tags.js"></script>'
        "<h1>Flight results</h1>"
        "<table><tr><td>LHR-JFK</td><td>&pound;412</td></tr></table>"
        '<form><input name="q"><button>Search</button></form>',
    )

    assert await ChallengeDetector().describe(page) is None


@pytest.mark.asyncio
async def test_a_page_that_merely_names_the_vendors_is_not_a_wall(browser) -> None:
    """A consent-manager vendor list / privacy policy names every vendor."""
    page = await _offline_page(browser)
    await _set(
        page,
        "<h1>Privacy &amp; cookie preferences</h1>"
        "<p>We share data with the following processors: DataDome, "
        "AWS WAF (awswaf), Arkose Labs (FunCaptcha) and GeeTest.</p>"
        "<script>var vendors = ['datadome','awswaf','arkoselabs','initGeetest'];</script>"
        "<p>Read the full policy below.</p>",
    )

    assert await ChallengeDetector().describe(page) is None


@pytest.mark.asyncio
async def test_ordinary_just_a_moment_copy_is_not_a_cloudflare_wall(browser) -> None:
    """"Just a moment" is ordinary English, not a managed interstitial."""
    page = await _offline_page(browser)
    await _set(
        page,
        "<h1>Order confirmed</h1>"
        "<p>Just a moment while we finish loading your dashboard.</p>"
        "<p>Checking your browser support is only needed on older devices.</p>"
        "<ul><li>Order 4471</li><li>Order 4472</li></ul>",
    )

    assert await ChallengeDetector().describe(page) is None


@pytest.mark.asyncio
async def test_an_unrendered_3ds_frame_is_not_a_wall(browser) -> None:
    """A checkout page that pre-creates a hidden ACS frame gates nothing yet."""
    page = await _offline_page(browser)
    await _set(
        page,
        "<h1>Checkout</h1>"
        '<iframe src="https://acs.example.test/3dsecure/step" '
        'style="display:none"></iframe>'
        '<button id="pay">Pay</button>',
    )

    assert await ChallengeDetector().describe(page) is None


# --------------------------------------------------------------------------
# THE BOUND: a genuinely rendered interstitial is STILL a wall.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_rendered_datadome_challenge_frame_is_still_a_wall(browser) -> None:
    page = await _offline_page(browser)
    await _set(
        page,
        '<script src="https://js.datadome.co/tags.js"></script>'
        '<iframe src="https://geo.captcha-delivery.com/captcha/?initialCid=x" '
        'style="width:600px;height:400px"></iframe>',
    )

    descriptor = await ChallengeDetector().describe(page)
    assert descriptor is not None
    assert descriptor.kind is ChallengeKind.DATADOME


@pytest.mark.asyncio
async def test_a_top_level_datadome_interstitial_is_still_a_wall(browser) -> None:
    """DataDome also serves the challenge as the top-level document."""
    page = await (await browser.new_context()).new_page()

    async def _serve(route):
        await route.fulfill(
            status=200,
            content_type="text/html",
            body="<html><body><h1>Please verify you are a human</h1></body></html>",
        )

    await page.route("**/*", _serve)
    await page.goto("https://geo.captcha-delivery.com/captcha/?initialCid=x")

    descriptor = await ChallengeDetector().describe(page)
    assert descriptor is not None
    assert descriptor.kind is ChallengeKind.DATADOME


@pytest.mark.asyncio
async def test_a_rendered_arkose_challenge_frame_is_still_a_wall(browser) -> None:
    page = await _offline_page(browser)
    await _set(
        page,
        '<iframe src="https://client-api.arkoselabs.com/fc/assets/ec-game-core/'
        'index.html?pk=KEY" style="width:400px;height:500px"></iframe>',
    )

    descriptor = await ChallengeDetector().describe(page)
    assert descriptor is not None
    assert descriptor.kind is ChallengeKind.ARKOSE


@pytest.mark.asyncio
async def test_a_rendered_aws_waf_captcha_is_still_a_wall(browser) -> None:
    page = await _offline_page(browser)
    await _set(
        page,
        '<script src="https://abc.captcha.awswaf.com/abc/jsapi.js"></script>'
        "<h1>Solve this puzzle to continue</h1>"
        '<div id="captcha-container" style="width:400px;height:300px"></div>',
    )

    descriptor = await ChallengeDetector().describe(page)
    assert descriptor is not None
    assert descriptor.kind is ChallengeKind.AWS_WAF


@pytest.mark.asyncio
async def test_a_rendered_geetest_panel_is_still_a_wall(browser) -> None:
    page = await _offline_page(browser)
    await _set(
        page,
        "<script>window.initGeetest = function () {};</script>"
        '<div class="geetest_panel" style="width:320px;height:280px">'
        '<div class="geetest_holder"></div></div>',
    )

    descriptor = await ChallengeDetector().describe(page)
    assert descriptor is not None
    assert descriptor.kind is ChallengeKind.GEETEST_V3

    await _set(
        page,
        "<script>window.initGeetest4 = function () {};</script>"
        '<div class="geetest_box" style="width:320px;height:280px"></div>',
    )

    descriptor = await ChallengeDetector().describe(page)
    assert descriptor is not None
    assert descriptor.kind is ChallengeKind.GEETEST_V4


@pytest.mark.asyncio
async def test_a_cloudflare_managed_interstitial_is_still_a_wall(browser) -> None:
    page = await _offline_page(browser)
    # The real interstitial: the challenge platform injects _cf_chl_opt.
    await _set(
        page,
        "<script>window._cf_chl_opt = {cvId: '3'};</script>"
        "<h1>Just a moment...</h1>",
    )

    descriptor = await ChallengeDetector().describe(page)
    assert descriptor is not None
    assert descriptor.kind is ChallengeKind.CLOUDFLARE_MANAGED

    # And the script-corroborated text form, for a challenge page whose
    # _cf_chl_opt has not been evaluated yet.
    await _set(
        page,
        '<script src="/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1">'
        "</script><h1>Just a moment...</h1>"
        "<p>Checking your browser before accessing the site.</p>",
    )

    descriptor = await ChallengeDetector().describe(page)
    assert descriptor is not None
    assert descriptor.kind is ChallengeKind.CLOUDFLARE_MANAGED


@pytest.mark.asyncio
async def test_a_rendered_3ds_frame_is_still_a_wall(browser) -> None:
    page = await _offline_page(browser)
    await _set(
        page,
        '<iframe src="https://acs.example.test/3dsecure/step" '
        'style="width:400px;height:600px"></iframe>',
    )

    descriptor = await ChallengeDetector().describe(page)
    assert descriptor is not None
    assert descriptor.kind is ChallengeKind.THREE_DS


# --------------------------------------------------------------------------
# Hermetic lock: a ``-background`` signal can never become a blocking kind.
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "signal",
    [
        "arkose-background",
        "geetest-background",
        "aws-waf-background",
        "datadome-background",
        "cloudflare-background",
    ],
)
def test_a_background_signal_never_maps_to_a_blocking_kind(signal: str) -> None:
    """Provenance-only signals must never be promoted into a wall.

    ``from_snapshot`` matches signal names EXACTLY, so ``datadome-background``
    is not ``datadome`` today -- this pins that a future mapping entry cannot
    silently re-block the background case.
    """
    assert (
        ChallengeDetector.from_snapshot(
            {"url": "https://shop.example.test/cart", "signals": [signal]}
        )
        is None
    )
