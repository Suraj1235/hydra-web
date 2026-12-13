from __future__ import annotations

from types import SimpleNamespace
import importlib.util
from unittest.mock import patch

import pytest

from hydra_aci.challenges.detector import ChallengeDetector
from hydra_aci.challenges.models import (
    ChallengeDescriptor,
    ChallengeKind,
    SolutionLease,
    SolutionMaterial,
)
from hydra_aci.heads.head5_camouflage import BiometricCamouflage
from hydra_aci.heads.head6_vault import SecurityVault
from hydra_aci.heads.head7_router import HitlRouter
from hydra_aci.config import HydraConfig
from hydra_aci.enclave import BrowserEnclave


@pytest.mark.asyncio
async def test_real_chromium_detects_and_applies_challenges_through_h5_h6_h7() -> None:
    playwright_api = pytest.importorskip("playwright.async_api")
    try:
        playwright = await playwright_api.async_playwright().start()
        browser = await playwright.chromium.launch(headless=True)
    except Exception as exc:  # pragma: no cover - optional browser binary
        pytest.skip(f"Playwright Chromium is not provisioned: {exc}")

    try:
        context = await browser.new_context()
        page = await context.new_page()
        await page.set_content(
            """
            <script>
              window.grecaptcha = {execute: function() {}};
              grecaptcha.execute('v3-site-key', {action: 'checkout'});
            </script>
            """
        )

        detected_v3 = await ChallengeDetector().describe(page)

        assert detected_v3 is not None
        assert detected_v3.kind is ChallengeKind.RECAPTCHA_V3
        assert detected_v3.site_key == "v3-site-key"
        assert detected_v3.action == "checkout"
        assert detected_v3.parameters["userAgent"]

        await page.set_content(
            """
            <div class="cf-turnstile" data-sitekey="0x-site-key"
                 data-action="login" data-callback="onSolved"></div>
            <input type="hidden" name="cf-turnstile-response">
            <script>
              window.challengeCallbackToken = null;
              window.onSolved = (token) => { window.challengeCallbackToken = token; };
            </script>
            """
        )

        class Solver:
            async def solve(self, descriptor, config, *, vault, proxy=None):
                return SolutionLease(
                    provider="fixture",
                    task_id="fixture-1",
                    values={"token": "TOKEN_CANARY"},
                )

        vault = SecurityVault(key=b"R" * 32)
        camouflage = BiometricCamouflage()
        router = HitlRouter(vault=vault, camouflage=camouflage)
        router.challenge_solver = Solver()
        config = SimpleNamespace(is_capability_allowed=lambda _domain: True)

        challenge = await router.detect_challenge(page)
        resolved = await router.resolve_challenge(
            page,
            challenge,
            config,
            camouflage=camouflage,
        )

        assert challenge == "turnstile"
        assert resolved is True
        assert await page.locator('[name="cf-turnstile-response"]').input_value() == "TOKEN_CANARY"
        assert await page.evaluate("window.challengeCallbackToken") == "TOKEN_CANARY"

        descriptor = ChallengeDescriptor(
            kind=ChallengeKind.CLOUDFLARE_MANAGED,
            page_url="https://example.test/protected",
            proxy_required=True,
        )
        cookies_applied = await camouflage.apply_challenge_solution(
            page,
            descriptor,
            SolutionMaterial(
                {"cookie:cf_clearance": "CLEARANCE_CANARY"},
                "UA_CANARY",
            ),
        )

        assert cookies_applied is True
        cookies = await context.cookies("https://example.test/")
        assert [(cookie["name"], cookie["value"]) for cookie in cookies] == [
            ("cf_clearance", "CLEARANCE_CANARY")
        ]
    finally:
        await browser.close()
        await playwright.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["camoufox", "patchright"])
async def test_real_stealth_backend_executes_h5_challenge_mutation(backend: str) -> None:
    if importlib.util.find_spec(backend) is None:
        pytest.skip(f"optional {backend} backend is not installed")

    enclave = BrowserEnclave(
        config=HydraConfig(browser_backend=backend, headless=True),
        backend_override=backend,
    )
    with patch("hydra_aci.authorization.is_authorized", return_value=True):
        try:
            page = await enclave.start()
            await page.set_content(
                '<div class="cf-turnstile" data-callback="solved"></div>'
                '<input name="cf-turnstile-response">'
                '<script>window.solved=(token)=>window.appliedToken=token;</script>'
            )
            applied = await BiometricCamouflage().inject_captcha_token(
                page,
                "turnstile",
                "STEALTH_TOKEN_CANARY",
            )

            assert enclave.get_fingerprint_report()["backend"] == backend
            assert applied is True
            assert await page.locator('[name="cf-turnstile-response"]').input_value() == (
                "STEALTH_TOKEN_CANARY"
            )
            if backend == "camoufox":
                callback_token = await page.evaluate("mw:window.appliedToken")
            else:
                callback_token = await page.evaluate(
                    "window.appliedToken",
                    isolated_context=False,
                )
            assert callback_token == "STEALTH_TOKEN_CANARY"
        finally:
            await enclave.close()


@pytest.mark.asyncio
async def test_empty_hcaptcha_placeholder_is_not_a_wall() -> None:
    """An empty `.h-captcha` placeholder div (no rendered iframe) must NOT be
    detected as a challenge: Wikipedia's sandbox edit form carries exactly such a
    dormant placeholder yet is fully editable, and blocking on it refused C15.
    A VISIBLE hcaptcha iframe (a real rendered challenge) still detects."""
    playwright_api = pytest.importorskip("playwright.async_api")
    try:
        playwright = await playwright_api.async_playwright().start()
        browser = await playwright.chromium.launch(headless=True)
    except Exception as exc:  # pragma: no cover - optional browser binary
        pytest.skip(f"Playwright Chromium is not provisioned: {exc}")
    try:
        context = await browser.new_context()
        page = await context.new_page()
        # Dormant placeholder: div present, NO rendered iframe -> clear. (No live
        # api.js script -- that would actually render a real widget under
        # Playwright, which is the visible-wall case tested below.)
        await page.set_content(
            '<textarea id="wpTextbox1"></textarea>'
            '<div class="h-captcha" data-sitekey="k"></div>'
        )
        assert await ChallengeDetector().describe(page) is None

        # A rendered, visible hcaptcha iframe IS a wall.
        await page.set_content(
            '<div class="h-captcha" data-sitekey="k">'
            '<iframe src="https://newassets.hcaptcha.com/captcha/v1/frame" '
            'style="width:300px;height:80px"></iframe></div>'
        )
        descriptor = await ChallengeDetector().describe(page)
        assert descriptor is not None
        assert descriptor.kind is ChallengeKind.HCAPTCHA
    finally:
        await browser.close()


@pytest.mark.asyncio
async def test_dormant_challenge_technology_is_not_a_navigation_wall() -> None:
    """Challenge libraries and placeholders are common on otherwise usable
    pages. Only a rendered, visible challenge surface should block autonomous
    work; page-wide marketing prose must not be mistaken for WebAuthn."""
    playwright_api = pytest.importorskip("playwright.async_api")
    try:
        playwright = await playwright_api.async_playwright().start()
        browser = await playwright.chromium.launch(headless=True)
    except Exception as exc:  # pragma: no cover - optional browser binary
        pytest.skip(f"Playwright Chromium is not provisioned: {exc}")
    try:
        page = await (await browser.new_context()).new_page()
        await page.set_content(
            '<main><p>WebAuthn and security keys are supported for accounts.</p>'
            '<form><input type="email"><button>Subscribe</button></form>'
            '<div class="g-recaptcha" data-sitekey="recaptcha-key"></div>'
            '<div class="cf-turnstile" data-sitekey="turnstile-key"></div>'
            '<script src="/turnstile/v0/api.js?render=explicit"></script>'
            '</main>'
        )

        assert await ChallengeDetector().describe(page) is None

        await page.set_content(
            '<iframe src="https://www.google.com/recaptcha/api2/anchor?k=k" '
            'style="width:304px;height:78px"></iframe>'
        )
        descriptor = await ChallengeDetector().describe(page)
        assert descriptor is not None
        assert descriptor.kind is ChallengeKind.RECAPTCHA_V2

        await page.set_content(
            '<iframe src="https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/g/turnstile/if/ov2" '
            'style="width:300px;height:65px"></iframe>'
        )
        descriptor = await ChallengeDetector().describe(page)
        assert descriptor is not None
        assert descriptor.kind is ChallengeKind.TURNSTILE

        await page.set_content(
            '<input autocomplete="username webauthn" style="width:200px;height:32px">'
        )
        descriptor = await ChallengeDetector().describe(page)
        assert descriptor is not None
        assert descriptor.kind is ChallengeKind.WEBAUTHN
    finally:
        await browser.close()


@pytest.mark.asyncio
async def test_bare_contenteditable_is_surfaced_as_typeable_input() -> None:
    """A bare contenteditable (no role/id -- MediaWiki VisualEditor, Notion,
    Google Docs, rich editors) is exposed by the AXTree as role='document', so
    head4 never emitted an input tool for it and the agent could not type. H2's
    _enrich_contenteditable injects a synthetic typeable node with a stable
    selector; head4 surfaces it as input_*, and human_type lands text."""
    playwright_api = pytest.importorskip("playwright.async_api")
    try:
        playwright = await playwright_api.async_playwright().start()
        browser = await playwright.chromium.launch(headless=True)
    except Exception as exc:  # pragma: no cover - optional browser binary
        pytest.skip(f"Playwright Chromium is not provisioned: {exc}")
    try:
        from hydra_aci.heads.head2_compiler import AXTreeCompiler
        from hydra_aci.heads.head4_schema import SchemaEngine
        from hydra_aci.heads.head5_camouflage import BiometricCamouflage
        from hydra_aci.config import HydraConfig

        page = await (await browser.new_context()).new_page()
        await page.set_content(
            '<div contenteditable="true" style="width:400px;height:150px;border:1px solid"></div>'
        )
        tree = await AXTreeCompiler(config=HydraConfig()).compile_tree(page)
        tools = SchemaEngine().compile_schema(tree["simplified"], goal="type into the editor")
        input_tools = [t for t in tools if (t.get("meta") or {}).get("action") == "type"]
        assert input_tools, "no typeable tool surfaced for the contenteditable"
        sel = (input_tools[0].get("meta") or {}).get("selector")
        assert sel, "surfaced contenteditable input tool carries no selector"

        el = await page.wait_for_selector(sel, timeout=2000)
        await BiometricCamouflage().human_type(el, "hello [[Category:Test]]")
        got = await page.evaluate("() => document.querySelector('[contenteditable]').innerText")
        assert "Category:Test" in got
    finally:
        await browser.close()
