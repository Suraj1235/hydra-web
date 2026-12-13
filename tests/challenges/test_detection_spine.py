"""S9 regression: H7 detection must rest on a real blocking signal, and the
router must trust the typed CLEAR verdict instead of always running the broad
legacy selector sweep.

Models the LIVE failure: a real page whose typed detector *runs*
(``page.evaluate`` returns a dict) and reports **no** blocking signal, yet the
DOM contains a hidden CSRF / one-time-code remnant. Before the fix the router
discarded the CLEAR verdict and fell through to a fallback that was *broader*
than the typed detector (it matched ``input[name*='token']`` /
``input[name*='otp']`` with no visibility gate), driving an ordinary structured
page into the CHALLENGE state -- an intended-pathway (M1) violation.

The JS visibility/geometry gate inside ``_SNAPSHOT_JS`` runs only in a real
browser (JSDOM-free), so it is exercised on the live path; these hermetic tests
pin the router-level spine behaviour: PRESENT -> challenge, CLEAR -> no
challenge (no fallback), INDETERMINATE -> compatibility fallback.
"""
from __future__ import annotations

import pytest

from hydra_aci.challenges.detector import ChallengeDetector
from hydra_aci.challenges.models import DetectionStatus
from hydra_aci.heads.head7_router import HitlRouter


class _EvalPage:
    """A live-like page whose typed detector runs (``evaluate`` returns a value).

    ``snapshot`` is what ``page.evaluate(_SNAPSHOT_JS)`` yields: a dict models a
    page whose typed detector produced a verdict; a non-dict (e.g. ``None``)
    models a minimal adapter that cannot run the snapshot JS. ``selector_hits``
    lists substrings that, when present in a CSS selector, make
    ``query_selector`` return a live element -- used to model a hidden CSRF /
    OTP remnant that the compat fallback might over-match.
    """

    def __init__(self, snapshot, selector_hits=()):
        self.url = (snapshot or {}).get("url", "https://shop.example.test/cart") if isinstance(snapshot, dict) else "https://shop.example.test/cart"
        self._snapshot = snapshot
        self._selector_hits = tuple(selector_hits)

    def is_closed(self) -> bool:
        return False

    async def evaluate(self, _script, *_args):
        return self._snapshot

    async def query_selector(self, selector):
        for needle in self._selector_hits:
            if needle in selector:
                return object()
        return None


@pytest.mark.asyncio
async def test_typed_clear_verdict_is_trusted_and_suppresses_broad_fallback():
    """CLEAR from the typed detector must short-circuit: no fallback sweep.

    The page reports no blocking signal (``signals == []``) but a hidden
    one-time-code remnant is present. The router must return None, NOT drive the
    session into an MFA challenge.
    """
    router = HitlRouter(interactive=False)
    page = _EvalPage(
        {"url": "https://shop.example.test/cart", "signals": []},
        selector_hits=("otp",),  # a hidden OTP remnant the old fallback WOULD match
    )
    assert await router.detect_challenge(page) is None


@pytest.mark.asyncio
async def test_typed_present_verdict_reports_challenge():
    """PRESENT from the typed detector still yields the legacy challenge name."""
    router = HitlRouter(interactive=False)
    page = _EvalPage(
        {"url": "https://x.test/login", "signals": ["turnstile"], "siteKey": "k"}
    )
    assert await router.detect_challenge(page) == "turnstile"


@pytest.mark.asyncio
async def test_invisible_recaptcha_v3_is_not_a_blocking_wall():
    """An invisible/background reCAPTCHA (v3) gates only a submit ACTION, not the
    page. The router checkpoint must treat it as clear so a freely fillable form
    behind a .grecaptcha-badge (e.g. KFF's subsidy calculator, which was refused
    with 0 steps) is not walled off. The descriptor is still obtainable via
    describe() for the on-demand solver seam.

    Models the LIVE C17a failure: page.evaluate reports the background reCAPTCHA
    but no visible checkbox/open puzzle.
    """
    router = HitlRouter(interactive=False)
    page = _EvalPage(
        {"url": "https://www.kff.org/calc", "signals": ["recaptcha-v3"], "siteKey": "k"}
    )
    # Not a wall at the checkpoint...
    assert await router.detect_challenge(page) is None
    # ...but still detectable for the solver seam (describe stays PRESENT).
    assert await router.challenge_detector.describe(page) is not None


@pytest.mark.asyncio
async def test_visible_recaptcha_v2_wall_still_blocks():
    """A rendered v2 wall (visible checkbox / open puzzle -- the ``recaptcha-v2``
    signal, visibility-gated in _SNAPSHOT_JS) must still block at the checkpoint;
    only the invisible/background variant is exempt."""
    router = HitlRouter(interactive=False)
    page = _EvalPage(
        {"url": "https://x.test/login", "signals": ["recaptcha-v2"], "siteKey": "k"}
    )
    name = await router.detect_challenge(page)
    assert name is not None and "recaptcha" in name.lower()


@pytest.mark.asyncio
async def test_indeterminate_adapter_still_uses_compat_fallback():
    """A minimal adapter (evaluate returns a non-dict) keeps the compat sweep."""
    router = HitlRouter(interactive=False)
    page = _EvalPage(None, selector_hits=("totp",))
    assert await router.detect_challenge(page) == "mfa"


@pytest.mark.asyncio
async def test_indeterminate_fallback_no_longer_flags_bare_csrf_token_field():
    """The narrowed fallback must not treat a hidden CSRF token as MFA."""
    router = HitlRouter(interactive=False)
    page = _EvalPage(None, selector_hits=("token",))
    assert await router.detect_challenge(page) is None


@pytest.mark.asyncio
async def test_detector_detect_reports_tristate():
    det = ChallengeDetector()

    clear = await det.detect(_EvalPage({"url": "https://x.test/", "signals": []}))
    assert clear.status is DetectionStatus.CLEAR
    assert clear.descriptor is None

    present = await det.detect(
        _EvalPage({"url": "https://x.test/", "signals": ["turnstile"], "siteKey": "k"})
    )
    assert present.status is DetectionStatus.PRESENT
    assert present.descriptor is not None
    assert present.descriptor.kind.value == "turnstile"

    indet = await det.detect(_EvalPage(None))
    assert indet.status is DetectionStatus.INDETERMINATE
    assert indet.descriptor is None


@pytest.mark.asyncio
async def test_detector_detect_indeterminate_when_evaluate_raises():
    class Boom:
        url = "https://x.test/"

        async def evaluate(self, _script, *_args):
            raise RuntimeError("adapter cannot evaluate snapshot JS")

    result = await ChallengeDetector().detect(Boom())
    assert result.status is DetectionStatus.INDETERMINATE
    assert result.descriptor is None


@pytest.mark.asyncio
async def test_describe_is_byte_behaviour_identical_wrapper():
    """describe() must remain (descriptor|None): descriptor for PRESENT, None for CLEAR/INDETERMINATE."""
    det = ChallengeDetector()

    assert await det.describe(_EvalPage({"url": "https://x.test/", "signals": []})) is None
    assert await det.describe(_EvalPage(None)) is None

    descriptor = await det.describe(
        _EvalPage({"url": "https://x.test/", "signals": ["turnstile"], "siteKey": "k"})
    )
    assert descriptor is not None
    assert descriptor.kind.value == "turnstile"
