"""Tests for the robust _inject_solution and hardened detect_challenge in head7_router.py.

Covers:
1. reCAPTCHA v2 injection JS contains correct patterns:
   - sets value AND innerHTML on g-recaptcha-response
   - iterates Object.values(cfg.clients) rather than hardcoded [0]
   - dispatches input and change events
   - uses try/catch guards
2. hCaptcha injection:
   - sets both h-captcha-response and g-recaptcha-response fields
   - conditionally calls hcaptcha.execute() (not unconditionally)
   - dispatches change events
3. Turnstile injection:
   - does NOT reference turnstile.getTokenCallback (removed)
   - sets cf-turnstile-response field value
   - handles data-callback attribute
4. detect_challenge extended selectors (mock page.query_selector / evaluate).
5. All tokens remain as Playwright arguments (not interpolated into JS source).
"""
from unittest.mock import AsyncMock, MagicMock
import pytest

from hydra_aci.heads.head7_router import HitlRouter  # noqa: E402
from hydra_aci.heads.head5_camouflage import BiometricCamouflage  # noqa: E402


def _router():
    """A router wired to a real Head-5 camouflage.

    H7 owns the injection *intent* but delegates the actual ``page.evaluate``
    DOM write to Head 5's ``inject_captcha_token``. Because H5 issues the
    identical ``page.evaluate(js, token)`` against the same mock page, every
    JS-source / token-as-arg assertion below still holds verbatim.
    """
    return HitlRouter(camouflage=BiometricCamouflage())


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_page(url: str = "https://example.com/"):
    page = MagicMock()
    page.url = url
    page.query_selector = AsyncMock(return_value=None)
    page.evaluate = AsyncMock(return_value=None)
    page.fill = AsyncMock()
    return page


# ---------------------------------------------------------------------------
# 1. reCAPTCHA v2 injection JS quality
# ---------------------------------------------------------------------------

class TestRecaptchaInjectionJS:
    """The reCAPTCHA JS payload must use robust patterns."""

    @pytest.mark.asyncio
    async def test_sets_value_property(self):
        """JS must assign .value = t (not just innerHTML) for form submission."""
        router = _router()
        page = _make_page()
        await router._inject_solution(page, "recaptcha", "tok123")
        js = page.evaluate.call_args[0][0]
        assert "value = t" in js or ".value=t" in js or ".value = t" in js, (
            "reCAPTCHA JS should set .value on the textarea"
        )

    @pytest.mark.asyncio
    async def test_sets_inner_html(self):
        """JS must also set innerHTML for legacy-style reads."""
        router = _router()
        page = _make_page()
        await router._inject_solution(page, "recaptcha", "tok123")
        js = page.evaluate.call_args[0][0]
        assert "innerHTML" in js, "reCAPTCHA JS should set innerHTML"

    @pytest.mark.asyncio
    async def test_iterates_all_clients_not_hardcoded_zero(self):
        """JS must iterate clients via Object.values, not clients[0]."""
        router = _router()
        page = _make_page()
        await router._inject_solution(page, "recaptcha", "tok123")
        js = page.evaluate.call_args[0][0]
        # Must NOT use hardcoded index 0
        assert "clients[0]" not in js, (
            "JS must not use hardcoded clients[0]; must iterate all clients"
        )
        # Must use Object.values or Object.keys enumeration
        assert "Object.values" in js or "Object.keys" in js, (
            "JS must enumerate clients with Object.values/keys"
        )

    @pytest.mark.asyncio
    async def test_dispatches_input_and_change_events(self):
        """JS must dispatch both 'input' and 'change' events for SPA listeners."""
        router = _router()
        page = _make_page()
        await router._inject_solution(page, "recaptcha", "tok123")
        js = page.evaluate.call_args[0][0]
        assert "'input'" in js or '"input"' in js, "JS should dispatch 'input' event"
        assert "'change'" in js or '"change"' in js, "JS should dispatch 'change' event"

    @pytest.mark.asyncio
    async def test_wrapped_in_try_catch(self):
        """JS must contain try/catch guards."""
        router = _router()
        page = _make_page()
        await router._inject_solution(page, "recaptcha", "tok123")
        js = page.evaluate.call_args[0][0]
        assert "try" in js and "catch" in js, "reCAPTCHA injection JS must use try/catch"

    @pytest.mark.asyncio
    async def test_token_passed_as_second_arg(self):
        """Token must be the second positional argument, not interpolated."""
        router = _router()
        page = _make_page()
        token = "my_recaptcha_token"
        await router._inject_solution(page, "recaptcha", token)
        args = page.evaluate.call_args[0]
        assert len(args) == 2
        assert args[1] == token
        assert token not in args[0]

    @pytest.mark.asyncio
    async def test_calls_callback_functions_in_clients(self):
        """JS source must reference callback property names from client objects."""
        router = _router()
        page = _make_page()
        await router._inject_solution(page, "recaptcha", "tok")
        js = page.evaluate.call_args[0][0]
        # Should look for 'callback' (or variants) in client nested objects
        assert "callback" in js.lower(), (
            "reCAPTCHA JS must iterate and invoke callback functions from clients"
        )


# ---------------------------------------------------------------------------
# 2. hCaptcha injection JS quality
# ---------------------------------------------------------------------------

class TestHcaptchaInjectionJS:
    """The hCaptcha JS payload must set both response fields and guard execute()."""

    @pytest.mark.asyncio
    async def test_sets_h_captcha_response(self):
        """JS must set h-captcha-response field."""
        router = _router()
        page = _make_page()
        await router._inject_solution(page, "hcaptcha", "hcap_tok")
        js = page.evaluate.call_args[0][0]
        assert "h-captcha-response" in js, "JS must target h-captcha-response field"

    @pytest.mark.asyncio
    async def test_sets_g_recaptcha_response_for_compat(self):
        """JS must also set g-recaptcha-response for hCaptcha compat layer."""
        router = _router()
        page = _make_page()
        await router._inject_solution(page, "hcaptcha", "hcap_tok")
        js = page.evaluate.call_args[0][0]
        assert "g-recaptcha-response" in js, (
            "JS must set g-recaptcha-response for hCaptcha compatibility"
        )

    @pytest.mark.asyncio
    async def test_hcaptcha_callback_is_conditional(self):
        """JS must guard the hCaptcha callback with a typeof-function check, not call it unconditionally.

        The token-injection path resolves an *already solved* hCaptcha, so it
        drives the widget's ``data-callback`` (the function the page registered
        to receive the token) rather than ``hcaptcha.execute()`` (which would
        start a fresh challenge). The invocation is still fully conditional --
        it fires only when the named global resolves to a function.
        """
        router = _router()
        page = _make_page()
        await router._inject_solution(page, "hcaptcha", "hcap_tok")
        js = page.evaluate.call_args[0][0]
        assert "typeof" in js and "function" in js, (
            "JS must guard the hCaptcha callback invocation with a typeof-function check"
        )

    @pytest.mark.asyncio
    async def test_dispatches_change_event(self):
        """JS must dispatch change event on hCaptcha fields."""
        router = _router()
        page = _make_page()
        await router._inject_solution(page, "hcaptcha", "hcap_tok")
        js = page.evaluate.call_args[0][0]
        assert "'change'" in js or '"change"' in js, "hCaptcha JS must dispatch change event"

    @pytest.mark.asyncio
    async def test_token_as_second_arg(self):
        """Token must be second positional arg, not in JS source."""
        router = _router()
        page = _make_page()
        token = "hcap_secret_token"
        await router._inject_solution(page, "hcaptcha", token)
        args = page.evaluate.call_args[0]
        assert args[1] == token
        assert token not in args[0]

    @pytest.mark.asyncio
    async def test_sets_value_not_just_innerHTML(self):
        """hCaptcha JS must set .value for form serialization."""
        router = _router()
        page = _make_page()
        await router._inject_solution(page, "hcaptcha", "hcap_tok")
        js = page.evaluate.call_args[0][0]
        assert ".value" in js, "hCaptcha JS must set .value on the response fields"


# ---------------------------------------------------------------------------
# 3. Turnstile injection JS quality
# ---------------------------------------------------------------------------

class TestTurnstileInjectionJS:
    """The Turnstile JS payload must NOT use the non-existent getTokenCallback."""

    @pytest.mark.asyncio
    async def test_no_get_token_callback(self):
        """turnstile.getTokenCallback does not exist — must not appear in JS."""
        router = _router()
        page = _make_page()
        await router._inject_solution(page, "turnstile", "cf_tok")
        js = page.evaluate.call_args[0][0]
        assert "getTokenCallback" not in js, (
            "turnstile.getTokenCallback does not exist in the CF API — remove it"
        )

    @pytest.mark.asyncio
    async def test_sets_cf_turnstile_response_field(self):
        """JS must set the cf-turnstile-response field value."""
        router = _router()
        page = _make_page()
        await router._inject_solution(page, "turnstile", "cf_tok")
        js = page.evaluate.call_args[0][0]
        assert "cf-turnstile-response" in js, "JS must target cf-turnstile-response field"

    @pytest.mark.asyncio
    async def test_dispatches_change_event(self):
        """JS must dispatch change event on the Turnstile response field."""
        router = _router()
        page = _make_page()
        await router._inject_solution(page, "turnstile", "cf_tok")
        js = page.evaluate.call_args[0][0]
        assert "'change'" in js or '"change"' in js, "Turnstile JS must dispatch change event"

    @pytest.mark.asyncio
    async def test_handles_data_callback_attribute(self):
        """JS must check for data-callback attribute and invoke global if present."""
        router = _router()
        page = _make_page()
        await router._inject_solution(page, "turnstile", "cf_tok")
        js = page.evaluate.call_args[0][0]
        assert "data-callback" in js, (
            "Turnstile JS must check data-callback attribute on the widget element"
        )

    @pytest.mark.asyncio
    async def test_token_as_second_arg(self):
        """Token must be second positional arg, not in JS source."""
        router = _router()
        page = _make_page()
        token = "turnstile_secret"
        await router._inject_solution(page, "turnstile", token)
        args = page.evaluate.call_args[0]
        assert args[1] == token
        assert token not in args[0]

    @pytest.mark.asyncio
    async def test_sets_value_on_field(self):
        """Turnstile JS must set .value on the response input."""
        router = _router()
        page = _make_page()
        await router._inject_solution(page, "turnstile", "cf_tok")
        js = page.evaluate.call_args[0][0]
        assert ".value" in js, "Turnstile JS must set .value on the cf-turnstile-response field"


# ---------------------------------------------------------------------------
# 4. detect_challenge extended selector coverage
# ---------------------------------------------------------------------------

class TestDetectChallengeExtendedSelectors:
    """detect_challenge must identify a rendered challenge SURFACE -- and only
    that. The five tests below used to assert the opposite: that a DORMANT
    widget anchor is a wall. Each one is now inverted, because presence of an
    anchor is provenance, never a gate -- see
    ``tests/challenges/test_a_widget_anchor_is_not_a_wall.py`` for the measured
    ruling and the bound it must not cross."""

    @pytest.mark.asyncio
    async def test_bare_g_recaptcha_div_is_not_a_wall(self):
        """An empty .g-recaptcha holds an invisible badge as often as a widget."""
        router = _router()
        page = _make_page()

        async def _sel(selector):
            return MagicMock() if selector == ".g-recaptcha" else None

        page.query_selector = AsyncMock(side_effect=_sel)
        page.evaluate = AsyncMock(return_value=False)
        result = await router.detect_challenge(page)
        assert result is None, f"Expected no wall, got {result!r}"

    @pytest.mark.asyncio
    async def test_detects_recaptcha_by_rendered_iframe(self):
        """A rendered reCAPTCHA frame IS a wall -- the bound that must not move."""
        router = _router()
        page = _make_page()

        async def _sel(selector):
            return MagicMock() if "recaptcha" in selector else None

        page.query_selector = AsyncMock(side_effect=_sel)
        page.evaluate = AsyncMock(return_value=False)
        result = await router.detect_challenge(page)
        assert result == "recaptcha", f"Expected 'recaptcha', got {result!r}"

    @pytest.mark.asyncio
    async def test_bare_data_sitekey_is_not_a_wall(self):
        """[data-sitekey] is a generic anchor -- and it matched FIRST, so every
        dormant hCaptcha/Turnstile widget was reported as "recaptcha"."""
        router = _router()
        page = _make_page()

        async def _sel(selector):
            return MagicMock() if selector == "[data-sitekey]" else None

        page.query_selector = AsyncMock(side_effect=_sel)
        page.evaluate = AsyncMock(return_value=False)
        result = await router.detect_challenge(page)
        assert result is None, f"Expected no wall, got {result!r}"

    @pytest.mark.asyncio
    async def test_background_recaptcha_v3_script_is_not_a_wall(self):
        """The typed path calls this same script RECAPTCHA_V3, which
        ``_NONBLOCKING_CHALLENGE_KINDS`` rules is NOT a wall. The compat path
        called it "recaptcha": one page, two opposite verdicts."""
        router = _router()
        page = _make_page()
        page.query_selector = AsyncMock(return_value=None)
        page.evaluate = AsyncMock(return_value=True)  # v3 script present
        result = await router.detect_challenge(page)
        assert result is None, f"Expected no wall, got {result!r}"

    @pytest.mark.asyncio
    async def test_bare_h_captcha_div_is_not_a_wall(self):
        """Wikipedia's sandbox edit form carries one and is fully editable."""
        router = _router()
        page = _make_page()

        async def _sel(selector):
            return MagicMock() if selector == ".h-captcha" else None

        page.query_selector = AsyncMock(side_effect=_sel)
        page.evaluate = AsyncMock(return_value=False)
        result = await router.detect_challenge(page)
        assert result is None, f"Expected no wall, got {result!r}"

    @pytest.mark.asyncio
    async def test_detects_hcaptcha_by_rendered_widget_iframe(self):
        """A .h-captcha that actually holds an iframe IS a wall."""
        router = _router()
        page = _make_page()

        async def _sel(selector):
            return MagicMock() if selector == ".h-captcha iframe" else None

        page.query_selector = AsyncMock(side_effect=_sel)
        page.evaluate = AsyncMock(return_value=False)
        result = await router.detect_challenge(page)
        assert result == "hcaptcha", f"Expected 'hcaptcha', got {result!r}"

    @pytest.mark.asyncio
    async def test_bare_cf_turnstile_div_is_not_a_wall(self):
        """A placeholder with no response sink is a widget that never rendered."""
        router = _router()
        page = _make_page()

        async def _sel(selector):
            return MagicMock() if selector == ".cf-turnstile" else None

        page.query_selector = AsyncMock(side_effect=_sel)
        page.evaluate = AsyncMock(return_value=False)
        result = await router.detect_challenge(page)
        assert result is None, f"Expected no wall, got {result!r}"

    @pytest.mark.asyncio
    async def test_detects_turnstile_by_widget_with_unreadable_response_sink(self):
        """Widget + a response sink that cannot be read fails CLOSED: a rendered
        widget whose token state is unknown is treated as still unsolved."""
        router = _router()
        page = _make_page()

        async def _sel(selector):
            if selector == ".cf-turnstile":
                return MagicMock()
            if 'name^="cf-turnstile"' in selector:
                sink = MagicMock()
                sink.input_value = None  # not callable -> unreadable
                return sink
            return None

        page.query_selector = AsyncMock(side_effect=_sel)
        page.evaluate = AsyncMock(return_value=False)
        result = await router.detect_challenge(page)
        assert result == "turnstile", f"Expected 'turnstile', got {result!r}"

    @pytest.mark.asyncio
    async def test_detects_turnstile_by_challenges_cloudflare_iframe(self):
        """Detects Turnstile via challenges.cloudflare.com iframe src."""
        router = _router()
        page = _make_page()

        async def _sel(selector):
            return MagicMock() if "challenges.cloudflare.com" in selector else None

        page.query_selector = AsyncMock(side_effect=_sel)
        page.evaluate = AsyncMock(return_value=False)
        result = await router.detect_challenge(page)
        assert result == "turnstile", f"Expected 'turnstile', got {result!r}"

    @pytest.mark.asyncio
    async def test_detects_mfa_by_totp_name_in_indeterminate_fallback(self):
        """Compat fallback (INDETERMINATE adapter only): a totp field name is a
        best-effort MFA hint when the typed snapshot detector cannot run
        (``evaluate`` yields a non-dict). On a real page the visibility-gated
        typed detector runs and its CLEAR/PRESENT verdict is trusted instead --
        see ``tests/challenges/test_detection_spine.py`` for the invariant-14
        spine (CLEAR trusted, ``token`` no longer flagged)."""
        router = _router()
        page = _make_page()

        async def _sel(selector):
            return MagicMock() if "totp" in selector else None

        page.query_selector = AsyncMock(side_effect=_sel)
        page.evaluate = AsyncMock(return_value=False)  # INDETERMINATE -> fallback
        result = await router.detect_challenge(page)
        assert result == "mfa", f"Expected 'mfa', got {result!r}"

    @pytest.mark.asyncio
    async def test_detects_mfa_by_one_time_code_autocomplete(self):
        """A real ``input[autocomplete='one-time-code']`` (the HTML standard OTP
        autofill marker) is a genuine MFA/OTP signal even in the compat
        fallback."""
        router = _router()
        page = _make_page()

        async def _sel(selector):
            return MagicMock() if "one-time-code" in selector else None

        page.query_selector = AsyncMock(side_effect=_sel)
        page.evaluate = AsyncMock(return_value=False)
        result = await router.detect_challenge(page)
        assert result == "mfa", f"Expected 'mfa', got {result!r}"

    @pytest.mark.asyncio
    async def test_detect_no_challenge_returns_none(self):
        """Returns None when no selectors match and no script detected."""
        router = _router()
        page = _make_page()
        page.query_selector = AsyncMock(return_value=None)
        page.evaluate = AsyncMock(return_value=False)
        result = await router.detect_challenge(page)
        assert result is None

    @pytest.mark.asyncio
    async def test_detect_challenge_evaluate_exception_handled(self):
        """detect_challenge handles evaluate exceptions gracefully (v3 script check)."""
        router = _router()
        page = _make_page()
        page.query_selector = AsyncMock(return_value=None)
        page.evaluate = AsyncMock(side_effect=Exception("evaluate error"))
        # Should not raise; should continue and return None
        result = await router.detect_challenge(page)
        assert result is None


# ---------------------------------------------------------------------------
# 5. Unknown challenge type safety
# ---------------------------------------------------------------------------

class TestUnknownChallengeType:
    """Unknown challenge types must not call evaluate and must not raise."""

    @pytest.mark.asyncio
    async def test_unknown_does_not_call_evaluate(self):
        router = _router()
        page = _make_page()
        await router._inject_solution(page, "funkycaptcha", "sometoken")
        page.evaluate.assert_not_called()

    @pytest.mark.asyncio
    async def test_empty_string_challenge_type(self):
        router = _router()
        page = _make_page()
        await router._inject_solution(page, "", "sometoken")
        page.evaluate.assert_not_called()


# ---------------------------------------------------------------------------
# 6. Injection resilience (evaluate raises an exception)
# ---------------------------------------------------------------------------

class TestInjectionResilience:
    """_inject_solution must not propagate exceptions from page.evaluate."""

    @pytest.mark.asyncio
    async def test_evaluate_exception_does_not_propagate_recaptcha(self):
        router = _router()
        page = _make_page()
        page.evaluate = AsyncMock(side_effect=Exception("playwright error"))
        # Must not raise
        await router._inject_solution(page, "recaptcha", "tok")

    @pytest.mark.asyncio
    async def test_evaluate_exception_does_not_propagate_hcaptcha(self):
        router = _router()
        page = _make_page()
        page.evaluate = AsyncMock(side_effect=RuntimeError("browser crash"))
        await router._inject_solution(page, "hcaptcha", "tok")

    @pytest.mark.asyncio
    async def test_evaluate_exception_does_not_propagate_turnstile(self):
        router = _router()
        page = _make_page()
        page.evaluate = AsyncMock(side_effect=ConnectionError("closed"))
        await router._inject_solution(page, "turnstile", "tok")


# ---------------------------------------------------------------------------
# 7. Injection logs success message
# ---------------------------------------------------------------------------

class TestInjectionLogging:
    """_inject_solution must log a success message after successful inject."""

    @pytest.mark.asyncio
    async def test_logs_injection_success_recaptcha(self, caplog):
        import logging
        from unittest.mock import AsyncMock
        router = _router()
        page = _make_page()
        page.evaluate = AsyncMock(return_value=True)  # DOM write applied -> success log fires
        with caplog.at_level(logging.INFO, logger="hydra_aci.heads.head5"):
            await router._inject_solution(page, "recaptcha", "tok")
        assert any("Injected" in r.message and "recaptcha" in r.message for r in caplog.records), (
            "Should log injection success for recaptcha"
        )

    @pytest.mark.asyncio
    async def test_logs_injection_success_hcaptcha(self, caplog):
        import logging
        from unittest.mock import AsyncMock
        router = _router()
        page = _make_page()
        page.evaluate = AsyncMock(return_value=True)  # DOM write applied -> success log fires
        with caplog.at_level(logging.INFO, logger="hydra_aci.heads.head5"):
            await router._inject_solution(page, "hcaptcha", "tok")
        assert any("Injected" in r.message and "hcaptcha" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_logs_injection_success_turnstile(self, caplog):
        import logging
        from unittest.mock import AsyncMock
        router = _router()
        page = _make_page()
        page.evaluate = AsyncMock(return_value=True)  # DOM write applied -> success log fires
        with caplog.at_level(logging.INFO, logger="hydra_aci.heads.head5"):
            await router._inject_solution(page, "turnstile", "tok")
        assert any("Injected" in r.message and "turnstile" in r.message for r in caplog.records)
