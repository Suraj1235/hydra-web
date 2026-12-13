"""A dormant widget anchor must never manufacture an anti-bot wall.

THE DEFECT
----------
``ChallengeDetector`` was hardened so a vendor's mere PRESENCE is provenance,
not a wall (``tests/challenges/test_a_vendor_name_is_not_a_wall.py``). Head 7's
compatibility fallback -- ``HitlRouter.detect_challenge``, reached whenever the
typed detector returns ``INDETERMINATE`` -- kept the old presence-only rules::

    '.g-recaptcha', '#g-recaptcha', '[data-sitekey]'   -> "recaptcha"
    script[src*="recaptcha/api.js"]                    -> "recaptcha"
    '.h-captcha', '[data-hcaptcha-widget-id]'          -> "hcaptcha"
    '.cf-turnstile', '#cf-turnstile-container'         -> "turnstile"
    'iframe[src*="acs"]', 'iframe[src*="3ds"]'         -> "3d_secure"

Every one of those matches a DORMANT anchor: an invisible reCAPTCHA badge, an
empty ``.h-captcha`` placeholder (Wikipedia's sandbox edit form -- the measured
C15 refusal), a generic ``[data-sitekey]`` attribute, a ``display:none`` ACS
frame a checkout page pre-creates, or a CDN path that merely spells "acs".
``recaptcha/api.js`` is doubly wrong: on the typed path the very same script
becomes ``RECAPTCHA_V3``, which ``_NONBLOCKING_CHALLENGE_KINDS`` explicitly
rules is NOT a wall -- so one page got two opposite verdicts depending on which
path ran.

REACHABILITY (measured, not assumed)
------------------------------------
``INDETERMINATE`` is not a hypothetical "minimal adapter". ``_SNAPSHOT_JS``
runs in the page's MAIN world and touches ``document.scripts``,
``getComputedStyle``, ``CSS.escape`` and a dozen other globals; a page that
breaks any of them -- which is precisely what a hostile anti-bot page does --
makes ``page.evaluate`` throw, and ``detect()`` reports ``INDETERMINATE``.
Playwright's ``query_selector`` and ``ElementHandle.is_visible()`` run in an
ISOLATED world, so they still answer correctly on that same page. Measured on
real headless Chromium: status ``indeterminate``, ``query_selector`` -> a live
handle, ``is_visible()`` -> ``False`` for the 0-height placeholder. So the
fallback is live production code, AND a real visibility gate is available to
it -- it does not have to be invented.

PREDICTION (written before the fix)
-----------------------------------
Observable: ``HitlRouter().detect_challenge(page)`` on a real Chromium page
whose main world is tampered so the snapshot throws.

Wall -> clear (these FAIL before the fix; measured verdicts in brackets):
  1. background ``recaptcha/api.js`` only        [recaptcha] -> None
  2. an empty ``.g-recaptcha`` placeholder       [recaptcha] -> None
  3. an empty ``.h-captcha`` placeholder         [recaptcha] -> None
  4. ``[data-sitekey]`` on an ordinary form      [recaptcha] -> None
  5. a bare ``.cf-turnstile``, no response sink  [recaptcha] -> None
  6. ``iframe[src*="acs"]`` on a CDN path        [3d_secure] -> None
  7. a ``display:none`` 3-D Secure ACS frame     [3d_secure] -> None

THE BOUND THAT MUST NOT MOVE (a rendered challenge is STILL detected):
  8.  a visible reCAPTCHA bframe (open puzzle)          -> recaptcha
  9.  a visible reCAPTCHA anchor (checkbox)             -> recaptcha
  10. a visible hCaptcha iframe                         -> hcaptcha
  11. a visible ``.h-captcha`` holding a real iframe    -> hcaptcha
  12. a visible Turnstile iframe                        -> turnstile
  13. a Turnstile widget + an EMPTY response sink       -> turnstile
      (today "recaptcha", via ``[data-sitekey]`` -- a correction, not a loss)
  14. a visible 3-D Secure ACS frame                    -> 3d_secure
  15. an adapter whose handles cannot answer visibility still walls on a
      challenge-origin frame: presence is all such a path can observe.

``_await_cloudflare_self_clear`` used the same ungated text regex, and a false
"still blocking" there is NOT a bounded wait -- ``cloudflare_managed`` has no
auto-solver, so the poll expiring routes straight to escalation, i.e. a wall:
  16. a page whose own copy says "Just a moment", no challenge platform
      -> cleared (True). BOUND: ``window._cf_chl_opt`` -> False, and
      ``/cdn-cgi/challenge-platform/`` + the phrase -> False.

REFUTED IF: any of 1-7 already returns ``None`` before the change, or any of
8-15 returns ``None`` after it, or 16's two bound cases return ``True``.
"""
from __future__ import annotations

from typing import Any

import pytest
import pytest_asyncio

from hydra_aci.challenges.detector import ChallengeDetector
from hydra_aci.challenges.models import DetectionStatus
from hydra_aci.heads.head7_router import HitlRouter

# _SNAPSHOT_JS reads ``document.scripts`` on its second line. Overriding it to
# throw is what a hostile anti-bot page does to a main-world probe -- and it is
# the exact condition that routes Head 7 into the compat fallback.
_TAMPER = (
    "<script>Object.defineProperty(document,'scripts',"
    "{get(){throw new Error('main world is not yours');}});</script>"
)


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


async def _offline_page(browser: Any):
    """A page with no egress at all: every subresource request is aborted."""
    page = await (await browser.new_context()).new_page()

    async def _abort(route):
        await route.abort()

    await page.route("**/*", _abort)
    return page


async def _compat(browser: Any, body: str):
    """Set ``body`` on a page whose typed snapshot CANNOT run, then ask H7.

    Asserts the routing premise in-line: if the typed detector ever became able
    to run here, these cases would stop exercising the compat fallback and the
    whole file would silently stop testing what it claims to.
    """
    page = await _offline_page(browser)
    await page.set_content(_TAMPER + body, wait_until="domcontentloaded")
    status = (await ChallengeDetector().detect(page)).status
    assert status is DetectionStatus.INDETERMINATE, (
        f"premise broken: expected the compat fallback, got {status}"
    )
    return await HitlRouter(interactive=False).detect_challenge(page)


# --------------------------------------------------------------------------
# Wall -> clear: a dormant anchor is not a wall.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_background_recaptcha_script_is_not_a_wall(browser) -> None:
    """The typed path calls this RECAPTCHA_V3, which is explicitly NOT a wall."""
    assert await _compat(
        browser,
        '<script src="https://www.google.com/recaptcha/api.js?render=KEY"></script>'
        "<h1>Subsidy calculator</h1>"
        '<form><input name="income"><button>Estimate</button></form>',
    ) is None


@pytest.mark.asyncio
async def test_an_empty_recaptcha_placeholder_is_not_a_wall(browser) -> None:
    assert await _compat(
        browser,
        '<div class="g-recaptcha" data-sitekey="KEY" data-size="invisible"></div>'
        "<h1>Article</h1><p>Body copy.</p>",
    ) is None


@pytest.mark.asyncio
async def test_an_empty_hcaptcha_placeholder_is_not_a_wall(browser) -> None:
    """Wikipedia's sandbox edit form carries one and is fully editable."""
    assert await _compat(
        browser,
        '<div class="h-captcha" data-sitekey="KEY"></div>'
        '<textarea name="wpTextbox1">edit me</textarea><button>Save</button>',
    ) is None


@pytest.mark.asyncio
async def test_a_bare_data_sitekey_attribute_is_not_a_wall(browser) -> None:
    """``[data-sitekey]`` is a generic widget anchor -- and it matched FIRST, so
    it reported every dormant hCaptcha/Turnstile anchor as "recaptcha"."""
    assert await _compat(
        browser,
        '<form><input name="q"><div data-sitekey="KEY"></div>'
        "<button>Search</button></form><h1>Results</h1>",
    ) is None


@pytest.mark.asyncio
async def test_a_bare_turnstile_placeholder_is_not_a_wall(browser) -> None:
    assert await _compat(
        browser,
        '<div class="cf-turnstile" data-sitekey="0xKEY"></div>'
        "<h1>Documentation</h1><p>Read on.</p>",
    ) is None


@pytest.mark.asyncio
async def test_a_cdn_path_spelling_acs_is_not_a_3ds_wall(browser) -> None:
    """``iframe[src*="acs"]`` matched any URL containing those three letters."""
    assert await _compat(
        browser,
        '<iframe src="https://cdn.example.test/acs/player.html" '
        'style="width:640px;height:360px"></iframe><h1>Video</h1>',
    ) is None


@pytest.mark.asyncio
async def test_an_unrendered_3ds_frame_is_not_a_wall(browser) -> None:
    assert await _compat(
        browser,
        '<iframe src="https://acs.example.test/3dsecure/step" '
        'style="display:none"></iframe><button id="pay">Pay</button>',
    ) is None


# --------------------------------------------------------------------------
# THE BOUND: a rendered challenge surface is STILL a wall.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_visible_recaptcha_puzzle_is_still_a_wall(browser) -> None:
    """The open bframe sits AFTER the 0-height anchor in the DOM, so a check
    that stops at the first match would miss it."""
    assert await _compat(
        browser,
        '<div class="g-recaptcha"><iframe '
        'src="https://www.google.com/recaptcha/api2/anchor?k=KEY" '
        'style="width:304px;height:0"></iframe></div>'
        '<iframe src="https://www.google.com/recaptcha/api2/bframe?k=KEY" '
        'style="width:400px;height:580px"></iframe>',
    ) == "recaptcha"


@pytest.mark.asyncio
async def test_a_visible_recaptcha_checkbox_is_still_a_wall(browser) -> None:
    assert await _compat(
        browser,
        '<iframe src="https://www.google.com/recaptcha/api2/anchor?k=KEY" '
        'style="width:304px;height:78px"></iframe>',
    ) == "recaptcha"


@pytest.mark.asyncio
async def test_a_visible_hcaptcha_iframe_is_still_a_wall(browser) -> None:
    assert await _compat(
        browser,
        '<iframe src="https://newassets.hcaptcha.com/captcha/v1/x/frame" '
        'style="width:303px;height:78px"></iframe>',
    ) == "hcaptcha"


@pytest.mark.asyncio
async def test_a_rendered_hcaptcha_widget_is_still_a_wall(browser) -> None:
    assert await _compat(
        browser,
        '<div class="h-captcha" style="width:303px;height:78px">'
        '<iframe src="https://hcaptcha.com/x" style="width:303px;height:78px">'
        "</iframe></div>",
    ) == "hcaptcha"


@pytest.mark.asyncio
async def test_a_visible_turnstile_iframe_is_still_a_wall(browser) -> None:
    assert await _compat(
        browser,
        '<iframe src="https://challenges.cloudflare.com/cdn-cgi/'
        'challenge-platform/x" style="width:300px;height:65px"></iframe>',
    ) == "turnstile"


@pytest.mark.asyncio
async def test_a_turnstile_widget_with_an_empty_sink_is_still_a_wall(browser) -> None:
    """Rendering creates the response sink before a token exists -- the same
    unresolved-contract rule ``_SNAPSHOT_JS`` uses. Today this reports
    "recaptcha" (via ``[data-sitekey]``); naming it correctly is a fix, not a
    loss of detection."""
    assert await _compat(
        browser,
        '<div class="cf-turnstile" data-sitekey="0xKEY"></div>'
        '<input type="hidden" name="cf-turnstile-response">',
    ) == "turnstile"


@pytest.mark.asyncio
async def test_a_solved_turnstile_widget_is_not_a_wall(browser) -> None:
    """A sink already carrying a token is a SOLVED widget, not a gate."""
    assert await _compat(
        browser,
        '<div class="cf-turnstile" data-sitekey="0xKEY"></div>'
        '<input type="hidden" name="cf-turnstile-response" value="TOKEN">',
    ) is None


@pytest.mark.asyncio
async def test_a_visible_3ds_frame_is_still_a_wall(browser) -> None:
    assert await _compat(
        browser,
        '<iframe src="https://acs.example.test/3dsecure/step" '
        'style="width:400px;height:600px"></iframe>',
    ) == "3d_secure"


# --------------------------------------------------------------------------
# An adapter that cannot answer visibility: presence is all it can observe.
# --------------------------------------------------------------------------


class _BlindAdapter:
    """A page whose ``evaluate`` cannot run the snapshot and whose element
    handles answer nothing -- the minimal adapter the compat path exists for.

    Selectors match EXACTLY: a substring double would let ``.h-captcha`` answer
    for ``.h-captcha iframe``, i.e. it would report a rendered widget when only
    the dormant placeholder is present, and the test would grade the wrong page.
    """

    url = "https://minimal.example.test/checkout"

    def __init__(self, *selectors: str) -> None:
        self._selectors = frozenset(selectors)

    def is_closed(self) -> bool:
        return False

    async def evaluate(self, _script, *_args):
        return None  # -> INDETERMINATE

    async def query_selector(self, selector: str):
        return object() if selector in self._selectors else None


@pytest.mark.asyncio
async def test_a_blind_adapter_still_walls_on_a_challenge_origin_frame() -> None:
    """No visibility signal exists here, so a challenge-ORIGIN frame -- a
    selector that is specific rather than generic -- must still be a wall."""
    router = HitlRouter(interactive=False)
    assert await router.detect_challenge(
        _BlindAdapter('iframe[src*="hcaptcha"]')
    ) == "hcaptcha"
    assert await router.detect_challenge(
        _BlindAdapter('iframe[src*="3dsecure"]')
    ) == "3d_secure"


@pytest.mark.asyncio
async def test_a_blind_adapter_does_not_wall_on_a_dormant_anchor() -> None:
    """A generic anchor says nothing about a rendered surface on ANY path."""
    router = HitlRouter(interactive=False)
    assert await router.detect_challenge(_BlindAdapter("[data-sitekey]")) is None
    assert await router.detect_challenge(_BlindAdapter(".g-recaptcha")) is None
    assert await router.detect_challenge(_BlindAdapter(".h-captcha")) is None
    assert await router.detect_challenge(_BlindAdapter(".cf-turnstile")) is None


# --------------------------------------------------------------------------
# The Cloudflare self-clear poll must agree with the detector that ruled.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ordinary_just_a_moment_copy_counts_as_cleared(browser) -> None:
    """A false "still blocking" is not a bounded wait: ``cloudflare_managed``
    has no auto-solver, so the poll expiring routes straight to escalation."""
    page = await _offline_page(browser)
    await page.set_content(
        "<h1>Order confirmed</h1>"
        "<p>Just a moment while we finish loading your dashboard.</p>",
        wait_until="domcontentloaded",
    )
    router = HitlRouter(interactive=False)
    assert await router._await_cloudflare_self_clear(page, attempts=1, interval=0) is True


@pytest.mark.asyncio
async def test_a_real_managed_interstitial_is_not_reported_clear(browser) -> None:
    page = await _offline_page(browser)
    await page.set_content(
        "<script>window._cf_chl_opt = {cvId: '3'};</script><h1>Just a moment...</h1>",
        wait_until="domcontentloaded",
    )
    router = HitlRouter(interactive=False)
    assert await router._await_cloudflare_self_clear(page, attempts=1, interval=0) is False

    await page.set_content(
        '<script src="/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1">'
        "</script><h1>Just a moment...</h1>"
        "<p>Checking your browser before accessing the site.</p>",
        wait_until="domcontentloaded",
    )
    assert await router._await_cloudflare_self_clear(page, attempts=1, interval=0) is False
