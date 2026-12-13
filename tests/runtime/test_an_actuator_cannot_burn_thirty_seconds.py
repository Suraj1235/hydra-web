"""An actuator aimed at a control that is not there must fail fast.

MEASURED. `grep -rn "set_default_timeout" hydra_aci/` returns NOTHING, and H5's
actuator primitives pass no `timeout=`:

    element.fill(value)            locator.press(key)
    locator.select_option(...)     page.select_option(selector, ...)
    locator.set_input_files(...)   element.hover()

So every one of them inherits Playwright's **30-second default**. Navigation is
bounded (`_NAV_GOTO_TIMEOUT_MS` = 45s) and a whole tool call is bounded
(`step_timeout` = 120s), but a single actuator inside a step can burn 30s of a
board class's ~200s wall.

MEASURED CONSEQUENCE on the C17c class, in the k=3 run that FAILED:

    ERROR: select_option failed: Page.select_option: Timeout 30000ms exceeded.

...against a control whose panel was still collapsed. One doomed actuator spent
a seventh of the run's budget waiting for an element that could not become
actionable, and the run then hit `max_steps_reached`. The vision's third
consequence is explicit: unattended means everything is bounded.

⚠ WHY A PAGE-LEVEL DEFAULT RATHER THAN SEVEN `timeout=` ARGUMENTS.
`set_default_timeout` is Playwright's own mechanism and covers every actuator,
including ones not enumerated above and any added later -- threading an argument
through seven call sites would leave the eighth unbounded, which is exactly the
"fixed here, not there" shape this file already suffers from (nine other calls in
the same module DO pass `timeout=`).

⚠ SAFE BY MEASUREMENT: only one `wait_for_selector` in the package omits an
explicit timeout, and it is inside a docstring -- so a page default lands on the
actuators and essentially nothing else. Navigation is unaffected: `goto` passes
its own bound and `set_default_navigation_timeout` is deliberately NOT set.
"""

from __future__ import annotations

import pytest

from hydra_aci.enclave import _ACTUATOR_TIMEOUT_MS, BrowserEnclave


class _FakePage:
    def __init__(self) -> None:
        self.action_timeout = None
        self.navigation_timeout = None

    def set_default_timeout(self, timeout: float) -> None:
        self.action_timeout = timeout

    def set_default_navigation_timeout(self, timeout: float) -> None:  # pragma: no cover
        self.navigation_timeout = timeout


def _enclave_with(page) -> BrowserEnclave:
    enclave = object.__new__(BrowserEnclave)
    enclave.page = page
    enclave._fingerprint_backend = "test"
    return enclave


def test_every_page_gets_a_bounded_action_timeout() -> None:
    """THE DEFECT: nothing bounded an actuator, so all of them waited 30s."""
    page = _FakePage()
    _enclave_with(page)._tag_page_backend()

    assert page.action_timeout == _ACTUATOR_TIMEOUT_MS


def test_the_bound_is_meaningfully_below_playwrights_default() -> None:
    """A 'bound' equal to the default bounds nothing."""
    assert _ACTUATOR_TIMEOUT_MS < 30_000, _ACTUATOR_TIMEOUT_MS


def test_the_bound_leaves_room_for_a_slow_hydration() -> None:
    """THE OTHER SIDE. Too tight and a legitimately slow SPA control fails that
    would have worked -- trading a budget defect for a capability one.
    `_settle_after_server_work` already spends up to 15s per submit, so an
    actuator bound must be the same order, not a fraction of it."""
    assert _ACTUATOR_TIMEOUT_MS >= 8_000, _ACTUATOR_TIMEOUT_MS


def test_navigation_is_left_alone() -> None:
    """`goto` already carries its own explicit bound; overriding the navigation
    default here would silently change page-load behaviour too."""
    page = _FakePage()
    _enclave_with(page)._tag_page_backend()

    assert page.navigation_timeout is None


def test_a_page_that_cannot_take_a_timeout_is_not_fatal() -> None:
    """Backends and doubles vary. The existing hook is best-effort and stays so
    -- a page that cannot be configured must not break the mount."""

    class _Bare:
        pass

    _enclave_with(_Bare())._tag_page_backend()  # must not raise


def test_the_backend_tag_still_happens() -> None:
    """THE BOUND on the hook itself: it had one job before this and keeps it."""
    page = _FakePage()
    _enclave_with(page)._tag_page_backend()

    assert getattr(page, "_hydra_browser_backend", None) == "test"


@pytest.mark.asyncio
async def test_a_doomed_actuator_fails_fast_in_a_real_browser() -> None:
    """THE LIVE SHAPE, hermetically: a control that can never become actionable.

    Without a bound this is Playwright's 30s. The assertion is deliberately
    generous -- it is checking that the 30s default no longer applies, not
    timing the machine.
    """
    import time

    playwright_api = pytest.importorskip("playwright.async_api")
    playwright = await playwright_api.async_playwright().start()
    try:
        browser = await playwright.chromium.launch(headless=True)
    except Exception as exc:  # pragma: no cover - no browser here
        await playwright.stop()
        pytest.skip(f"chromium unavailable: {exc}")
    try:
        page = await browser.new_page()
        await page.set_content(
            '<div style="display:none"><select name="t"><option>10</option></select></div>'
        )
        _enclave_with(page)._tag_page_backend()

        started = time.monotonic()
        with pytest.raises(Exception):
            await page.select_option('select[name="t"]', "10")
        elapsed = time.monotonic() - started

        assert elapsed < 25.0, f"took {elapsed:.1f}s -- the 30s default still applies"
    finally:
        await browser.close()
        await playwright.stop()
