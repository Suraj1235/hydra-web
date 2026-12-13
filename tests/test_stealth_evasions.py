"""Real-browser tests for the Head-5 fingerprint-evasion bundle.

These exercise ``BiometricCamouflage.apply_stealth_evasions`` — the opt-in
(``config.stealth_mode``-gated) JS-fingerprint layer that Head 5 installs via
``page.add_init_script`` *before* navigation. Unlike the unit-level
``test_camouflage_stealth.py`` (which only inspects the JS source strings),
this suite launches a real headless Chromium, applies the evasions through
H5, navigates to a ``data:``/``about:blank`` document, and reads back the
observable ``navigator`` / ``window`` shape via ``page.evaluate``.

The evasions are an OPERATOR OPT-IN: with ``stealth_mode`` off they must NOT
be applied (``navigator.webdriver`` stays at its automation default).
"""
from __future__ import annotations

import types

import pytest

playwright_async = pytest.importorskip("playwright.async_api")


def _cfg(stealth: bool):
    """A minimal config stand-in exposing only the gate H5 reads."""
    return types.SimpleNamespace(stealth_mode=stealth)


async def _launch_page(pw):
    browser = await pw.chromium.launch(headless=True)
    context = await browser.new_context()
    page = await context.new_page()
    return browser, page


@pytest.mark.asyncio
async def test_evasions_applied_change_real_browser_fingerprint():
    """With stealth_mode on, the bundle is installed and observable in-page."""
    from hydra_aci.heads.head5_camouflage import (
        BiometricCamouflage,
        STEALTH_WEBGL_RENDERER,
        STEALTH_WEBGL_VENDOR,
        STEALTH_VENDOR,
    )

    async with playwright_async.async_playwright() as pw:
        browser, page = await _launch_page(pw)
        try:
            cam = BiometricCamouflage()
            applied = await cam.apply_stealth_evasions(page, _cfg(True))
            assert applied is True, "apply must report success when stealth_mode is on"

            # Init scripts run for every document, including about:blank.
            await page.goto("about:blank")

            webdriver = await page.evaluate("() => navigator.webdriver")
            assert webdriver is False, f"navigator.webdriver must be false (real-Chrome value), got {webdriver!r}"

            # toString disguise: our patched native methods must report the
            # native string, not their patched JS source, so fingerprinters
            # doing fn.toString() cannot tell they were replaced.
            query_tostring = await page.evaluate(
                "() => navigator.permissions.query.toString()"
            )
            assert "[native code]" in query_tostring, (
                f"patched permissions.query must look native, got {query_tostring!r}"
            )
            gl_tostring = await page.evaluate(
                "() => { const c = document.createElement('canvas').getContext('webgl');"
                " return c ? c.getParameter.toString() : 'function getParameter() { [native code] }'; }"
            )
            assert "[native code]" in gl_tostring, (
                f"patched WebGL getParameter must look native, got {gl_tostring!r}"
            )

            has_chrome = await page.evaluate(
                "() => !!(window.chrome && window.chrome.runtime && "
                "typeof window.chrome.csi === 'function' && "
                "typeof window.chrome.loadTimes === 'function' && window.chrome.app)"
            )
            assert has_chrome is True, "window.chrome (app/csi/loadTimes/runtime) must exist"

            plugins_len = await page.evaluate("() => navigator.plugins.length")
            assert plugins_len > 0, "navigator.plugins must be populated"

            mime_len = await page.evaluate("() => navigator.mimeTypes.length")
            assert mime_len > 0, "navigator.mimeTypes must be populated"

            first_lang = await page.evaluate("() => navigator.languages[0]")
            assert first_lang == "en-US", f"languages[0] must be en-US, got {first_lang!r}"

            vendor = await page.evaluate("() => navigator.vendor")
            assert vendor == STEALTH_VENDOR, f"navigator.vendor must be {STEALTH_VENDOR!r}"

            hw = await page.evaluate("() => navigator.hardwareConcurrency")
            assert hw >= 4, f"hardwareConcurrency must be >= 4, got {hw!r}"

            mem = await page.evaluate("() => navigator.deviceMemory")
            assert mem >= 8, f"deviceMemory must be >= 8, got {mem!r}"

            # WebGL UNMASKED_RENDERER(37446)/UNMASKED_VENDOR(37445) spoof.
            gl_renderer = await page.evaluate(
                """() => {
                    const c = document.createElement('canvas');
                    const gl = c.getContext('webgl') || c.getContext('experimental-webgl');
                    if (!gl) return null;
                    return gl.getParameter(37446);
                }"""
            )
            assert gl_renderer == STEALTH_WEBGL_RENDERER, (
                f"UNMASKED_RENDERER must be spoofed value, got {gl_renderer!r}"
            )
            gl_vendor = await page.evaluate(
                """() => {
                    const c = document.createElement('canvas');
                    const gl = c.getContext('webgl') || c.getContext('experimental-webgl');
                    if (!gl) return null;
                    return gl.getParameter(37445);
                }"""
            )
            assert gl_vendor == STEALTH_WEBGL_VENDOR, (
                f"UNMASKED_VENDOR must be spoofed value, got {gl_vendor!r}"
            )

            # permissions.query stays consistent (notifications -> prompt), no throw.
            perm_state = await page.evaluate(
                """async () => {
                    const r = await navigator.permissions.query({name: 'notifications'});
                    return r.state;
                }"""
            )
            assert perm_state == "prompt", f"notifications permission must be 'prompt', got {perm_state!r}"

            # canPlayType answers for a common codec.
            can_play = await page.evaluate(
                "() => document.createElement('video').canPlayType('video/mp4; codecs=\"avc1.42E01E\"')"
            )
            assert can_play in ("probably", "maybe"), f"canPlayType should answer for mp4, got {can_play!r}"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_evasions_not_applied_when_stealth_mode_off():
    """With stealth_mode off, the bundle is NOT installed (opt-in respected)."""
    from hydra_aci.heads.head5_camouflage import BiometricCamouflage

    async with playwright_async.async_playwright() as pw:
        browser, page = await _launch_page(pw)
        try:
            cam = BiometricCamouflage()
            applied = await cam.apply_stealth_evasions(page, _cfg(False))
            assert applied is False, "apply must be a no-op when stealth_mode is off"

            await page.goto("about:blank")

            # A bare Playwright-controlled Chromium reports webdriver === true.
            # Because we did NOT install the evasion, it must remain truthy
            # (i.e. NOT the undefined the bundle would have produced).
            webdriver = await page.evaluate("() => navigator.webdriver")
            assert webdriver is not None, (
                "webdriver must keep its automation default when stealth is off"
            )
            assert webdriver is True
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_apply_reads_gate_from_constructor_config():
    """The gate may be threaded via the constructor config as well as the arg."""
    from hydra_aci.heads.head5_camouflage import BiometricCamouflage

    async with playwright_async.async_playwright() as pw:
        browser, page = await _launch_page(pw)
        try:
            # stealth off via constructor config, no per-call override -> no-op.
            cam_off = BiometricCamouflage(config=_cfg(False))
            assert await cam_off.apply_stealth_evasions(page) is False

            # stealth on via constructor config -> applied.
            cam_on = BiometricCamouflage(config=_cfg(True))
            assert await cam_on.apply_stealth_evasions(page) is True
            await page.goto("about:blank")
            assert await page.evaluate("() => navigator.webdriver") is False
        finally:
            await browser.close()
