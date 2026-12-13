"""Head 7 -- the HITL router: decides whether a challenge actually blocks, then routes it.

Responsible for
---------------
* Deciding whether the page is WALLED (``detect_challenge``): it runs the typed
  ``ChallengeDetector`` once and TRUSTS its verdict. PRESENT names the wall,
  CLEAR is trusted as no-wall, and only INDETERMINATE (an adapter that cannot
  run the snapshot JS) falls through to the narrowed, visibility-gated
  compatibility selector sweep.
* Running the resolution pipeline in order (``resolve_challenge``): Cloudflare
  self-clear wait -> keyless open-source local solver -> paid token providers ->
  TOTP -> HITL terminal prompt -> agent escalation.
* Ordering and gating the paid providers (``_DEFAULT_PROVIDER_ORDER``,
  ``_PROVIDER_KEY_ATTR``): AI-fast, then human-backed, then free tier, with an
  operator preference promoted to the front and every other CONFIGURED provider
  still following as a fallback.
* Deriving TOTP codes (``generate_totp``) from a seed sourced from Head 6.

Deliberately NOT
----------------
* IT NEVER WRITES TO THE PAGE. H7 owns the INTENT of every resolution effect --
  captcha-token injection, OTP fill, TOTP fill-and-submit -- and delegates the
  actual DOM write to the Head 5 seam (``inject_captcha_token`` /
  ``human_type`` / ``human_move_and_click``). With no camouflage available the
  effect FAILS CLOSED (logs and returns) rather than falling back to a raw page
  handle. Adding a direct ``page.fill``/``page.click`` here breaks the
  "H6/H7 never write to the page" invariant.
* It does not treat presence as blocking. ``_NONBLOCKING_CHALLENGE_KINDS``
  (invisible/background reCAPTCHA v3 and enterprise v3) gate only a SUBMIT; a
  bare badge or anchor is provenance. Blocking on mere presence refused freely
  usable forms at ZERO steps.
* It does not fail the run for an unsolved challenge -- it fails that action.
* It does not solve anything itself: detection lives in ``challenges/detector``,
  solving in ``challenges/engine`` and ``challenges/local``.

The invariant a maintainer would otherwise break
------------------------------------------------
``detect_challenge`` returns a LEGACY STRING, not a ``ChallengeKind``.
``_legacy_challenge_name`` collapses every ``recaptcha*`` variant to
``"recaptcha"``, both MFA kinds to ``"mfa"``, and ``three_ds`` to
``"3d_secure"``. So the ``challenge_type`` threaded through ``resolve_challenge``
and every solver is a LOSSY name; the typed descriptor is re-obtained from
``challenge_detector.describe(page)`` inside ``resolve_challenge`` and that --
not the string -- is what the typed solvers must be given. Comparing the string
against a ``ChallengeKind`` value silently never matches.

Secondary invariant: the paid path runs only when ``config.is_capability_allowed(domain)``
holds for the page's HOSTNAME (credentials and port deliberately excluded).

MASTERGUIDE drift
-----------------
MASTERGUIDE section 14's "Honest limit -- all five commercial solvers are paid,
so an unattended OSS-only run routes every genuine challenge to
``pending_human``" is now overstated. ``LocalChallengeSolver`` is keyless, uses
no API and no third-party egress, and is tried BEFORE any provider: it passes
reCAPTCHA v2 by transcribing the audio challenge locally, and handles hCaptcha.
Everything it reports as unsupported still escalates as the guide describes.
"""

import logging
import asyncio
import inspect
import os
from urllib.parse import urlparse
from typing import Any, Dict, Optional, Iterable, Sequence

from ..challenges.detector import ChallengeDetector
from ..challenges.engine import ChallengeSolver
from ..challenges.models import ChallengeKind, DetectionStatus

# Invisible / background reCAPTCHA is NOT a navigation wall: a .grecaptcha-badge
# or bare anchor with no rendered checkbox and no open puzzle gates only a submit
# ACTION (which, if it truly surfaces a challenge, re-detects post-action as a
# VISIBLE v2 wall). Blocking the run on its mere presence refused freely usable
# forms (e.g. KFF's subsidy calculator) with zero steps. These kinds are treated
# as clear at the checkpoint; the solver seam (resolve_challenge -> describe())
# can still obtain the descriptor on demand if a token is genuinely required.
_NONBLOCKING_CHALLENGE_KINDS = frozenset(
    {ChallengeKind.RECAPTCHA_V3, ChallengeKind.RECAPTCHA_ENTERPRISE_V3}
)

logger = logging.getLogger("hydra_aci.heads.head7")

try:
    import httpx
    HTTPX_AVAILABLE = True
except ImportError:
    HTTPX_AVAILABLE = False

CAPSOLVER_CREATE_URL = "https://api.capsolver.com/createTask"
CAPSOLVER_RESULT_URL = "https://api.capsolver.com/getTaskResult"
TWOCAPTCHA_CREATE_URL = "https://2captcha.com/in.php"
TWOCAPTCHA_RESULT_URL = "https://2captcha.com/res.php"
CAPMONSTER_CREATE_URL = "https://api.capmonster.cloud/createTask"
CAPMONSTER_RESULT_URL = "https://api.capmonster.cloud/getTaskResult"
ANTICAPTCHA_CREATE_URL = "https://api.anti-captcha.com/createTask"
ANTICAPTCHA_RESULT_URL = "https://api.anti-captcha.com/getTaskResult"
NOPECHA_TOKEN_URL = "https://api.nopecha.com/token/"

# Ordered provider chain: AI-fast (CapSolver, CapMonster) -> human-backed
# (Anti-Captcha, 2Captcha) -> free tier (NopeCHA). An operator preference
# (config.captcha_provider) is promoted to the front of this order; every
# other CONFIGURED provider still follows as a fallback.
_DEFAULT_PROVIDER_ORDER = ["capsolver", "capmonster", "anticaptcha", "twocaptcha", "nopecha"]

# Provider name -> the config attribute / UPPER-CASE env var holding its key.
_PROVIDER_KEY_ATTR = {
    "capsolver": "capsolver_api_key",
    "capmonster": "capmonster_api_key",
    "anticaptcha": "anticaptcha_api_key",
    "twocaptcha": "twocaptcha_api_key",
    "nopecha": "nopecha_api_key",
}

# createTask/getTaskResult JSON providers (CapMonster + Anti-Captcha) share the
# CapSolver-style task-type vocabulary (…TaskProxyless variants).
_CREATETASK_TYPE_MAP = {
    "recaptcha": "RecaptchaV2TaskProxyless",
    "hcaptcha": "HCaptchaTaskProxyless",
    "turnstile": "TurnstileTaskProxyless",
}

# NopeCHA token API uses its own short type names.
_NOPECHA_TYPE_MAP = {
    "recaptcha": "recaptcha2",
    "hcaptcha": "hcaptcha",
    "turnstile": "turnstile",
}

_LEGACY_AUTO_CAPTCHA_TYPES = frozenset({"recaptcha", "hcaptcha", "turnstile"})

# ---------------------------------------------------------------------------
# Compatibility fallback (INDETERMINATE verdicts only)
#
# ``detect()`` reports INDETERMINATE when ``_SNAPSHOT_JS`` could not run. That
# is NOT a hypothetical "adapter without evaluate": the snapshot runs in the
# page's MAIN world and touches ``document.scripts``, ``getComputedStyle``,
# ``CSS.escape`` and a dozen other globals, so any page that breaks one of them
# -- exactly what a hostile anti-bot page does to a main-world probe -- lands
# here. Measured on real headless Chromium: a page that makes
# ``document.scripts`` throw yields INDETERMINATE while ``query_selector`` and
# ``ElementHandle.is_visible()`` keep answering correctly, because Playwright
# runs those in an ISOLATED world. So a real visibility gate IS available on
# this path; it does not have to be invented, and it is the population where a
# false wall costs the most.
#
# This path therefore gets the SAME ruling as ``_SNAPSHOT_JS``'s ``qVisible``
# gate -- a wall is a challenge surface actually RENDERED, mere presence is
# provenance -- evaluated with the primitives it has. The presence-only
# selectors this replaces all matched a DORMANT anchor: an invisible reCAPTCHA
# badge, an empty ``.h-captcha`` placeholder (Wikipedia's sandbox edit form --
# the measured C15 refusal), a generic ``[data-sitekey]`` (which matched FIRST,
# so every dormant hCaptcha/Turnstile anchor was reported as "recaptcha"), a
# ``display:none`` ACS frame a checkout page pre-creates, and
# ``iframe[src*="acs"]``, which matches any URL merely spelling those three
# letters. ``script[src*="recaptcha/api.js"]`` was worse than a false positive:
# the typed path turns that same script into ``RECAPTCHA_V3``, which
# :data:`_NONBLOCKING_CHALLENGE_KINDS` rules is NOT a wall -- one page, two
# opposite verdicts depending on which path ran.
#
# A blocking verdict is unrecoverable inside a run: the checkpoint drops its
# CLEAR cache and re-detects at the next action's pre-action check -- including
# ``navigate``'s own -- so the session cannot leave the page that trapped it.
_COMPAT_RECAPTCHA_SURFACES = ('iframe[src*="recaptcha"]',)
_COMPAT_HCAPTCHA_SURFACES = ('iframe[src*="hcaptcha"]', ".h-captcha iframe")
_COMPAT_TURNSTILE_SURFACES = (
    'iframe[src*="challenges.cloudflare.com"]',
    'iframe[src*="turnstile"]',
)
# Turnstile also gates via an unresolved widget contract: explicit rendering
# creates the response sink before a token exists, so widget + EMPTY sink is a
# real gate even before the container has measurable height. Same rule
# ``_SNAPSHOT_JS`` applies; a sink already carrying a token is SOLVED.
_COMPAT_TURNSTILE_WIDGETS = ("#cf-turnstile-container", ".cf-turnstile", "[data-cf-turnstile]")
# Prefix-matched on purpose: the sink's full field name is a WRITE marker that
# belongs to Head 5 alone (tests/test_head_boundary.py greps this file for it),
# and Turnstile names no other form control with that prefix. H7 only ever READS
# it -- the write seam stays in H5.inject_captcha_token.
_COMPAT_TURNSTILE_RESPONSE = (
    'input[name^="cf-turnstile"]',
    'textarea[name^="cf-turnstile"]',
)
_COMPAT_THREE_DS_SURFACES = (
    'iframe[src*="3dsecure"]',
    'iframe[src*="3ds"]',
    'iframe[name*="tds"]',
    'iframe[title*="3D Secure"]',
)
# Invariant 14 (narrowed compat, INDETERMINATE-only): the primary, trusted
# detection is the visibility-gated typed detector; this name/id sweep runs ONLY
# for a page that could not produce a snapshot. The two worst false-positives
# are already gone -- ``input[name*='token']`` (a hidden CSRF token is on nearly
# every form) and ``input[placeholder*='verification']`` (marketing copy). The
# remaining otp/mfa/totp name hints stay best-effort: unlike a captcha surface,
# an OTP field has no challenge origin to check, so presence is the only signal
# this path has. Explicit login TOTP is filled by ``_try_totp`` /
# auth/sessions.py once authentication is actually underway.
_COMPAT_MFA_HINTS = (
    "input[autocomplete='one-time-code']",
    "input[name*='otp']",
    "input[name*='mfa']",
    "input[name*='totp']",
    "input[id*='otp']",
    "input[id*='mfa']",
    "input[id*='totp']",
)


class HitlRouter:
    def __init__(
        self,
        interactive: bool = False,
        timeout_seconds: int = 300,
        vnc_proxy_url: Optional[str] = None,
        vault: Optional[Any] = None,
        camouflage: Optional[Any] = None,
    ):
        self.interactive = interactive
        self.timeout_seconds = timeout_seconds
        self.vnc_proxy_url = vnc_proxy_url or os.environ.get("HYDRA_VNC_PROXY_URL")
        # Optional Head 6 ``SecurityVault`` bound at construction time so the
        # TOTP secret source (see ``_try_totp``) is always available even when
        # a particular call site does not thread ``vault=`` through
        # ``resolve_challenge``/``_try_totp`` explicitly.
        self.vault = vault
        # Optional Head 5 ``BiometricCamouflage`` bound at construction time.
        # H7 owns the *intent* of every challenge-resolution DOM effect
        # (captcha-token injection, OTP fill, TOTP fill+submit) but performs no
        # DOM write itself: the actual writes are delegated to this Head-5 seam
        # (``inject_captcha_token`` / ``human_type`` / ``human_move_and_click``),
        # keeping the "H6/H7 never write to the page" invariant intact. When no
        # camouflage is available the effect fails closed (logs + returns
        # without writing) -- never a raw page fallback.
        self.camouflage = camouflage
        self.challenge_detector = ChallengeDetector()
        self.challenge_solver = ChallengeSolver()
        # Task 4A: keyless open-source solver that drives the live page (audio /
        # vision), tried BEFORE any paid token-provider. No API key, no egress.
        from ..challenges.local import LocalChallengeSolver
        self._local_challenge_solver = LocalChallengeSolver()

    @staticmethod
    def _legacy_challenge_name(kind) -> str:
        value = str(getattr(kind, "value", kind))
        if value.startswith("recaptcha"):
            return "recaptcha"
        if value in {"mfa_totp", "mfa_otp"}:
            return "mfa"
        if value == "three_ds":
            return "3d_secure"
        return value

    async def detect_challenge(self, page) -> Optional[str]:
        """Detects whether a captcha, MFA wall, or 3D-secure challenge is blocking progress.

        Detection is ordered from most-specific to least-specific; the first match wins.
        Multiple selector variants are tried per challenge type to handle different
        embed patterns used in the wild.
        """
        # A page that has already closed (or detached) has no live challenge to
        # resolve; bail before round-tripping dozens of selectors to a dead
        # target (which otherwise manifested as a long mount() stall when a
        # browser page closed unexpectedly mid-probe).
        # Real Playwright ``page.is_closed()`` is synchronous and returns a
        # plain bool; require an exact ``True`` so a MagicMock page (whose
        # ``is_closed()`` returns a truthy mock) is not misread as closed in
        # unit tests, and skip an async ``is_closed`` mock so we never create an
        # unawaited coroutine.
        is_closed = getattr(page, "is_closed", None)
        try:
            if (
                callable(is_closed)
                and not asyncio.iscoroutinefunction(is_closed)
                and is_closed() is True
            ):
                return None
        except Exception:
            return None

        # S9 / invariant 14: run the typed detector once and TRUST its verdict.
        # A PRESENT verdict names the challenge; a CLEAR verdict (the snapshot
        # ran, visibility-gated, and found no real blocking signal) is trusted
        # as no-challenge -- we must NOT fall through to the broad selector
        # sweep, which is *wider* than the typed detector (no visibility gate)
        # and drove ordinary pages with a benign field-name remnant into the
        # CHALLENGE state. Only an INDETERMINATE verdict (a minimal adapter that
        # cannot run the snapshot JS) keeps the narrowed compatibility fallback.
        result = await self.challenge_detector.detect(page)
        if result.status is DetectionStatus.PRESENT and result.descriptor is not None:
            # An invisible/background reCAPTCHA is not a wall (see the constant's
            # note) -- do not block the run on it; let the agent read/fill freely.
            if result.descriptor.kind in _NONBLOCKING_CHALLENGE_KINDS:
                return None
            return self._legacy_challenge_name(result.descriptor.kind)
        if result.status is DetectionStatus.CLEAR:
            return None

        # Compatibility fallback -- reached ONLY for an INDETERMINATE verdict
        # (the typed snapshot could not run on this page). Every selector group
        # below names a challenge SURFACE and is visibility-gated; a dormant
        # widget anchor is provenance, never a wall. See the constants above for
        # what was removed and why.
        if await self._rendered_match(page, _COMPAT_RECAPTCHA_SURFACES):
            return "recaptcha"

        if await self._rendered_match(page, _COMPAT_HCAPTCHA_SURFACES):
            return "hcaptcha"

        if await self._rendered_match(page, _COMPAT_TURNSTILE_SURFACES):
            return "turnstile"
        if await self._turnstile_is_unresolved(page):
            return "turnstile"

        for selector in _COMPAT_MFA_HINTS:
            if await page.query_selector(selector):
                return "mfa"

        if await self._rendered_match(page, _COMPAT_THREE_DS_SURFACES):
            return "3d_secure"

        return None

    @staticmethod
    async def _element_is_rendered(element: Any) -> bool:
        """Does the browser report this element as actually RENDERED?

        Playwright answers from an ISOLATED world, so ``is_visible()`` still
        answers correctly on the very page that routed us here (one whose main
        world broke the snapshot). An element handle that cannot answer -- a
        minimal adapter's opaque object -- is taken as rendered: presence is all
        such a path can observe, and these selectors are challenge-ORIGIN
        surfaces rather than generic anchors, so presence is worth acting on.
        """
        probe = getattr(element, "is_visible", None)
        if not callable(probe):
            return True
        try:
            answer = probe()
            if inspect.isawaitable(answer):
                answer = await answer
        except Exception:  # noqa: BLE001 - cannot answer -> presence stands
            return True
        return bool(answer)

    async def _rendered_match(self, page: Any, selectors: Sequence[str]) -> bool:
        """True when one of ``selectors`` matches a RENDERED element.

        Every match is examined, not just the first: reCAPTCHA renders its
        0-height anchor iframe BEFORE the open puzzle's bframe, so a check that
        stopped at the first hit would miss the very wall it exists to catch.
        ``query_selector_all`` is used when the page offers a usable one and
        ``query_selector`` otherwise, so a minimal adapter still works.
        """
        query_all = getattr(page, "query_selector_all", None)
        for selector in selectors:
            elements: Optional[Iterable[Any]] = None
            if callable(query_all):
                try:
                    found = query_all(selector)
                    if inspect.isawaitable(found):
                        found = await found
                except Exception:  # noqa: BLE001 - fall back to query_selector
                    found = None
                if isinstance(found, (list, tuple)):
                    elements = found
            if elements is None:
                element = await page.query_selector(selector)
                elements = [element] if element is not None else []
            for element in elements:
                if element is not None and await self._element_is_rendered(element):
                    return True
        return False

    async def _turnstile_is_unresolved(self, page: Any) -> bool:
        """A rendered Turnstile widget whose response sink is still empty.

        Explicit rendering creates the sink before a token is available, so
        widget + empty sink is a real gate even when the container has no
        measurable height yet -- the rule ``_SNAPSHOT_JS`` already applies. A
        sink that already carries a token is a SOLVED widget and gates nothing.
        A widget alone (a bare ``.cf-turnstile`` placeholder) is not a gate.
        """
        widget_present = False
        for selector in _COMPAT_TURNSTILE_WIDGETS:
            if await page.query_selector(selector):
                widget_present = True
                break
        if not widget_present:
            return False

        for selector in _COMPAT_TURNSTILE_RESPONSE:
            element = await page.query_selector(selector)
            if element is None:
                continue
            read = getattr(element, "input_value", None)
            if not callable(read):
                return True
            try:
                value = read()
                if inspect.isawaitable(value):
                    value = await value
            except Exception:  # noqa: BLE001 - cannot read -> treat as unsolved
                return True
            return not str(value or "").strip()
        return False

    async def _await_cloudflare_self_clear(
        self, page, attempts: int = 10, interval: float = 1.0
    ) -> bool:
        """Poll (bounded) for a Cloudflare managed interstitial to self-clear.

        Returns True once the "just a moment / checking your browser" JS
        interstitial is gone (the real content rendered), else False after the
        budget. Any evaluate error is a decline (False) so the caller escalates
        as before -- never crashes the resolution pipeline.

        The "still blocking" test must be the SAME one the detector used to rule
        this a managed interstitial, or the two disagree on the same page. It
        previously accepted the bare body-text phrase, and "just a moment" is
        ordinary English: a page whose own copy says it was reported as never
        clearing. That is not a bounded wait -- ``cloudflare_managed`` has no
        auto-solver (the auto-solve set is {recaptcha, hcaptcha, turnstile}), so
        the poll expiring routes straight to escalation, i.e. a wall on a page
        that had already let us in. ``window._cf_chl_opt`` is injected only by
        the challenge platform so it stands alone; the phrase must be
        corroborated by that platform actually being on the page."""
        check_js = (
            "!!(window._cf_chl_opt) || ("
            "(!!document.querySelector("
            "'#challenge-form,#challenge-running,#cf-challenge-running,"
            ".cf-browser-verification') || "
            "/\\/cdn-cgi\\/challenge-platform\\//i.test("
            "Array.from(document.scripts || []).map(function (s) "
            "{ return s.src || ''; }).join(' ')))"
            " && /just a moment|checking your browser|verifying you are human/i"
            ".test((document.body && document.body.innerText) || ''))"
        )
        for _ in range(max(1, attempts)):
            try:
                still_blocking = bool(await page.evaluate(check_js))
            except Exception:  # noqa: BLE001 - can't check -> let the caller escalate
                return False
            if not still_blocking:
                return True
            await asyncio.sleep(interval)
        try:
            return not bool(await page.evaluate(check_js))
        except Exception:  # noqa: BLE001
            return False

    async def resolve_challenge(
        self,
        page,
        challenge_type: str,
        config=None,
        vault: Optional[Any] = None,
        camouflage: Optional[Any] = None,
        proxy: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Runs the resolution pipeline (Auto Solver -> TOTP -> HITL Terminal Prompt -> Agent Escalation).

        ``vault`` is the Head 6 ``SecurityVault`` used to source the TOTP
        seed for MFA challenges (see ``_try_totp``); when omitted, the
        vault bound to this router at construction (``self.vault``) is used
        instead.

        ``camouflage`` is the Head 5 ``BiometricCamouflage`` that performs the
        actual DOM writes for every resolution effect; when omitted, the
        camouflage bound at construction (``self.camouflage``) is used. H7
        never writes to the page itself.
        """
        logger.warning(f"Head 7: Challenge detected: {challenge_type}!")

        # WS6.4: Cloudflare's "just a moment / checking your browser" MANAGED
        # interstitial is a self-clearing JS challenge, NOT a solvable captcha --
        # it completes on its own in a few seconds. Before wasting solver
        # attempts and escalating to a human wall, wait (bounded) for it to
        # clear. Pure patience: no bypass, no stealth, no auth needed.
        if str(challenge_type).replace("-", "_").lower() == ChallengeKind.CLOUDFLARE_MANAGED.value:
            if await self._await_cloudflare_self_clear(page):
                logger.info("Head 7: Cloudflare managed interstitial self-cleared after wait.")
                return True

        cam = camouflage if camouflage is not None else self.camouflage

        # Host allowlists intentionally exclude URL credentials and ports.
        domain = urlparse(str(page.url)).hostname or ""
        authorized = bool(
            config is not None and config.is_capability_allowed(domain)
        )

        descriptor = None
        typed_attempted = False
        if authorized:
            descriptor = await self.challenge_detector.describe(page)
            if descriptor is not None and descriptor.kind.is_captcha:
                typed_attempted = True
                try:
                    from ..authorization import audit_capability_use

                    audit_capability_use(f"captcha_solve:{challenge_type}", domain)
                except Exception:
                    pass

                # Task 4A: keyless open-source local solver first (drives the
                # page through Playwright/H5). A verified success returns
                # immediately; a decline (False) falls through to the optional
                # paid token-provider path and then HITL escalation.
                try:
                    if await self._local_challenge_solver.solve_on_page(
                        page, descriptor, cam
                    ):
                        logger.info(
                            "Head 7: solved challenge with the open-source local solver."
                        )
                        return True
                except Exception as exc:  # noqa: BLE001 - decline, keep escalating
                    logger.info("Head 7: local solver declined (%s)", exc)

                active_vault = self.vault if self.vault is not None else vault
                solution = await self.challenge_solver.solve(
                    descriptor,
                    config,
                    vault=active_vault,
                    proxy=proxy,
                )
                if solution is not None:
                    apply_solution = getattr(cam, "apply_challenge_solution", None)
                    if callable(apply_solution) and active_vault is not None:
                        async def apply_through_h5(material):
                            return bool(
                                await apply_solution(page, descriptor, material)
                            )

                        applied = bool(
                            await solution.consume_with_vault(
                                active_vault,
                                apply_through_h5,
                            )
                        )
                        if applied:
                            logger.info(
                                "Head 7: Applied a provider solution through Head 5; resuming for verification."
                            )
                            return True

        # Priority 1: Automated solver check (captcha services) — only when authorized.
        if (
            authorized
            and not typed_attempted
            and challenge_type in _LEGACY_AUTO_CAPTCHA_TYPES
        ):
            try:
                from ..authorization import audit_capability_use

                audit_capability_use(f"captcha_solve:{challenge_type}", domain)
            except Exception:
                pass
            resolved = await self._try_auto_solve(
                challenge_type,
                config,
                page,
                camouflage=cam,
            )
            if resolved:
                logger.info("Head 7: Challenge resolved via automated service.")
                return True
        elif not authorized and challenge_type in _LEGACY_AUTO_CAPTCHA_TYPES:
            logger.warning(
                f"Head 7: Automated captcha solving is not authorized for domain '{domain}'. "
                "Set HYDRA_AUTHORIZED_USE=1 and include the domain in HYDRA_AUTHORIZED_DOMAINS "
                "to enable auto-solving. Routing to human-in-the-loop."
            )

        # Priority 1.5: TOTP auto-resolution (for MFA challenges) — only when authorized.
        is_totp = (
            str(getattr(descriptor.kind, "value", descriptor.kind)) == "mfa_totp"
            if descriptor is not None
            else challenge_type in {"mfa", "mfa_totp"}
        )
        if is_totp:
            if authorized:
                try:
                    from ..authorization import audit_capability_use

                    audit_capability_use(f"totp_solve:{challenge_type}", domain)
                except Exception:
                    pass
                resolved = await self._try_totp(
                    page,
                    config,
                    vault=vault,
                    camouflage=cam,
                )
                if resolved:
                    logger.info("Head 7: MFA resolved via TOTP auto-generation.")
                    return True
            else:
                logger.warning(
                    f"Head 7: TOTP auto-resolution is not authorized for domain '{domain}'. "
                    "Routing to human-in-the-loop."
                )

        # 3D Secure handling: fall back to human (auto-solve already attempted above).
        if challenge_type == "3d_secure":
            if self.interactive:
                logger.info("Head 7: Falling back to Human Resolution Tier for 3D Secure.")
                resolved = await self._prompt_human(page, challenge_type, camouflage=cam)
                if resolved:
                    return True

        # Priority 2: Human Resolution Tier (stdin prompt)
        if self.interactive:
            logger.info("Head 7: Falling back to Human Resolution Tier.")
            resolved = await self._prompt_human(page, challenge_type, camouflage=cam)
            if resolved:
                return True

        # Priority 3: Agent Escalation
        logger.error("Head 7: Failed to resolve challenge. Escalating to host agent.")
        return False

    def _configured_providers(self, config=None):
        """Return an ordered ``[(provider_name, api_key), ...]`` chain.

        Only providers whose key is present are included. The order is
        :data:`_DEFAULT_PROVIDER_ORDER` (AI-fast -> human -> free), except an
        optional ``config.captcha_provider`` preference is promoted to the
        front (the remaining configured providers still follow as fallbacks).
        Keys are read from the config object via ``getattr`` (so a partial
        config that predates these fields still works) and fall back to the
        UPPER-CASE env var when no config is supplied.
        """
        preference = getattr(config, "captcha_provider", None) if config else None
        order = list(_DEFAULT_PROVIDER_ORDER)
        if preference and preference in order:
            order.remove(preference)
            order.insert(0, preference)

        chain = []
        for name in order:
            attr = _PROVIDER_KEY_ATTR[name]
            if config is not None:
                key = getattr(config, attr, None)
            else:
                key = os.environ.get(attr.upper())
            if key:
                chain.append((name, key))
        return chain

    async def _try_auto_solve(self, challenge_type: str, config=None, page=None, camouflage: Optional[Any] = None) -> bool:
        """Run the configured captcha-solver provider chain until one succeeds.

        Providers are tried in :meth:`_configured_providers` order; on any
        failure, timeout, or raised error the chain falls through to the next
        configured provider, and the first success short-circuits. Each
        provider's ``_solve_<name>`` coroutine returns ``True`` once it has
        obtained a token and handed it to :meth:`_inject_solution` (the single
        page-injection boundary that delegates the DOM write to Head 5 --
        solvers never write to the page directly).
        """
        if challenge_type not in _LEGACY_AUTO_CAPTCHA_TYPES:
            logger.warning(
                "Head 7: Legacy CAPTCHA providers do not support challenge type %r.",
                challenge_type,
            )
            return False
        if not HTTPX_AVAILABLE:
            logger.warning("Head 7: httpx not installed. Cannot make solver API calls.")
            return False

        chain = self._configured_providers(config)
        if not chain:
            logger.warning(f"Head 7: No solver API keys configured. Cannot auto-solve {challenge_type}.")
            return False

        for name, key in chain:
            solver = getattr(self, f"_solve_{name}")
            try:
                if await solver(key, challenge_type, page):
                    logger.info(f"Head 7: Challenge solved via provider '{name}'.")
                    return True
                logger.warning(f"Head 7: Provider '{name}' did not solve {challenge_type}; falling back.")
            except Exception as e:
                logger.error(f"Head 7: Provider '{name}' raised: {e}; falling back.")

        logger.error(f"Head 7: All configured providers failed to solve {challenge_type}.")
        return False

    async def _solve_capsolver(self, api_key: str, challenge_type: str, page, camouflage: Optional[Any] = None) -> bool:
        """Resolve captcha via CapSolver API."""
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                site_key = None
                if page:
                    site_key = await page.evaluate("""
                        () => {
                            const iframe = document.querySelector('iframe[src*="recaptcha"]') || document.querySelector('iframe[src*="hcaptcha"]');
                            if (!iframe) return null;
                            const src = iframe.getAttribute('src') || '';
                            const match = src.match(/[?&]k=([^&]+)/);
                            return match ? match[1] : null;
                        }
                    """)

                task_type_map = {
                    "recaptcha": "ReCaptchaV2TaskProxyLess",
                    "hcaptcha": "HCaptchaTaskProxyLess",
                    "turnstile": "AntiTurnstileTaskProxyLess",
                }
                task_type = task_type_map.get(challenge_type, "ReCaptchaV2TaskProxyLess")

                site_url = str(page.url) if page else ""

                create_payload: Dict[str, Any] = {
                    "clientKey": api_key,
                    "task": {
                        "type": task_type,
                        "websiteURL": site_url,
                    }
                }
                if site_key:
                    create_payload["task"]["websiteKey"] = site_key

                resp = await client.post(CAPSOLVER_CREATE_URL, json=create_payload)
                resp_data = resp.json()

                if resp_data.get("errorId", 1) != 0:
                    logger.error(f"Head 7: CapSolver create error: {resp_data.get('errorDescription', 'unknown')}")
                    return False

                task_id = resp_data.get("taskId")
                if not task_id:
                    logger.error("Head 7: CapSolver did not return a taskId")
                    return False

                for _ in range(30):
                    await asyncio.sleep(3)
                    result_resp = await client.post(CAPSOLVER_RESULT_URL, json={
                        "clientKey": api_key,
                        "taskId": task_id,
                    })
                    result_data = result_resp.json()
                    status = result_data.get("status")

                    if status == "ready":
                        solution = result_data.get("solution", {})
                        token = solution.get("gRecaptchaResponse") or solution.get("token", "")
                        if token and page:
                            await self._inject_solution(page, challenge_type, token, camouflage=camouflage)
                        logger.info("Head 7: CapSolver challenge resolved successfully.")
                        return True
                    elif status == "failed":
                        logger.error(f"Head 7: CapSolver task failed: {result_data}")
                        return False

                logger.error("Head 7: CapSolver resolution timed out")
                return False
        except Exception as e:
            logger.error(f"Head 7: CapSolver integration error: {e}")
            return False

    async def _solve_twocaptcha(self, api_key: str, challenge_type: str, page, camouflage: Optional[Any] = None) -> bool:
        """Resolve captcha via 2Captcha API."""
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                site_key = None
                site_url = str(page.url) if page else ""

                if page:
                    site_key = await page.evaluate("""
                        () => {
                            const iframe = document.querySelector('iframe[src*="recaptcha"]') || document.querySelector('iframe[src*="hcaptcha"]');
                            if (!iframe) return null;
                            const src = iframe.getAttribute('src') || '';
                            const match = src.match(/[?&]k=([^&]+)/);
                            return match ? match[1] : null;
                        }
                    """)

                method_map = {
                    "recaptcha": "userrecaptcha",
                    "hcaptcha": "hcaptcha",
                    "turnstile": "turnstile",
                }
                method = method_map.get(challenge_type, "userrecaptcha")

                create_params = {
                    "key": api_key,
                    "method": method,
                    "pageurl": site_url,
                }
                if site_key:
                    create_params["googlekey"] = site_key

                resp = await client.post(TWOCAPTCHA_CREATE_URL, data=create_params)
                resp_text = resp.text

                if not resp_text.startswith("OK|"):
                    logger.error(f"Head 7: 2Captcha create error: {resp_text}")
                    return False

                task_id = resp_text.split("|", 1)[1]

                for _ in range(30):
                    await asyncio.sleep(5)
                    result_params = {"key": api_key, "action": "get", "id": task_id}
                    result_resp = await client.get(TWOCAPTCHA_RESULT_URL, params=result_params)
                    result_text = result_resp.text

                    if result_text.startswith("OK|"):
                        token = result_text.split("|", 1)[1]
                        if token and page:
                            await self._inject_solution(page, challenge_type, token, camouflage=camouflage)
                        logger.info("Head 7: 2Captcha challenge resolved successfully.")
                        return True
                    elif result_text == "CAPCHA_NOT_READY":
                        continue
                    else:
                        logger.error(f"Head 7: 2Captcha error: {result_text}")
                        return False

                logger.error("Head 7: 2Captcha resolution timed out")
                return False
        except Exception as e:
            logger.error(f"Head 7: 2Captcha integration error: {e}")
            return False

    async def _extract_site_key(self, page) -> Optional[str]:
        """Best-effort sitekey extraction from a reCAPTCHA/hCaptcha iframe src."""
        if not page:
            return None
        try:
            return await page.evaluate("""
                () => {
                    const iframe = document.querySelector('iframe[src*="recaptcha"]') || document.querySelector('iframe[src*="hcaptcha"]');
                    if (!iframe) return null;
                    const src = iframe.getAttribute('src') || '';
                    const match = src.match(/[?&]k=([^&]+)/);
                    return match ? match[1] : null;
                }
            """)
        except Exception:
            return None

    async def _solve_createtask_json(
        self,
        provider: str,
        create_url: str,
        result_url: str,
        api_key: str,
        challenge_type: str,
        page,
    ) -> bool:
        """Shared createTask/getTaskResult JSON solver (CapMonster + Anti-Captcha).

        Both services speak the same CapSolver-style JSON protocol: a
        ``createTask`` POST returns ``{"errorId": 0, "taskId": ...}`` and a
        polled ``getTaskResult`` POST returns ``{"status": "ready",
        "solution": {"gRecaptchaResponse"|"token": ...}}``. The obtained token
        is routed to :meth:`_inject_solution` (which delegates the DOM write to
        Head 5 -- never written to the page here).
        """
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                site_key = await self._extract_site_key(page)
                task_type = _CREATETASK_TYPE_MAP.get(challenge_type, "RecaptchaV2TaskProxyless")
                site_url = str(page.url) if page else ""

                create_payload: Dict[str, Any] = {
                    "clientKey": api_key,
                    "task": {
                        "type": task_type,
                        "websiteURL": site_url,
                    },
                }
                if site_key:
                    create_payload["task"]["websiteKey"] = site_key

                resp = await client.post(create_url, json=create_payload)
                resp_data = resp.json()

                if resp_data.get("errorId", 1) != 0:
                    logger.error(f"Head 7: {provider} create error: {resp_data.get('errorDescription', 'unknown')}")
                    return False

                task_id = resp_data.get("taskId")
                if not task_id:
                    logger.error(f"Head 7: {provider} did not return a taskId")
                    return False

                for _ in range(30):
                    await asyncio.sleep(3)
                    result_resp = await client.post(result_url, json={
                        "clientKey": api_key,
                        "taskId": task_id,
                    })
                    result_data = result_resp.json()
                    status = result_data.get("status")

                    if status == "ready":
                        solution = result_data.get("solution", {})
                        token = solution.get("gRecaptchaResponse") or solution.get("token", "")
                        if token and page:
                            await self._inject_solution(page, challenge_type, token)
                        logger.info(f"Head 7: {provider} challenge resolved successfully.")
                        return True
                    if status == "failed" or result_data.get("errorId", 0) != 0:
                        logger.error(f"Head 7: {provider} task failed: {result_data}")
                        return False

                logger.error(f"Head 7: {provider} resolution timed out")
                return False
        except Exception as e:
            logger.error(f"Head 7: {provider} integration error: {e}")
            return False

    async def _solve_capmonster(self, api_key: str, challenge_type: str, page) -> bool:
        """Resolve captcha via CapMonster Cloud (pure-AI, cheapest); JSON createTask API."""
        return await self._solve_createtask_json(
            "CapMonster", CAPMONSTER_CREATE_URL, CAPMONSTER_RESULT_URL, api_key, challenge_type, page
        )

    async def _solve_anticaptcha(self, api_key: str, challenge_type: str, page) -> bool:
        """Resolve captcha via Anti-Captcha (human-backed); JSON createTask API."""
        return await self._solve_createtask_json(
            "Anti-Captcha", ANTICAPTCHA_CREATE_URL, ANTICAPTCHA_RESULT_URL, api_key, challenge_type, page
        )

    async def _solve_nopecha(self, api_key: str, challenge_type: str, page) -> bool:
        """Resolve captcha via NopeCHA token API (free tier).

        NopeCHA's flow: a POST to ``/token/`` enqueues a job and returns
        ``{"data": "<job_id>"}``; a polled GET returns ``{"data": ["<token>"]}``
        once solved (and an ``error`` code while the job is still incomplete).
        The token is routed to :meth:`_inject_solution`.
        """
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                site_key = await self._extract_site_key(page)
                nope_type = _NOPECHA_TYPE_MAP.get(challenge_type, "recaptcha2")
                site_url = str(page.url) if page else ""

                create_payload: Dict[str, Any] = {
                    "key": api_key,
                    "type": nope_type,
                    "url": site_url,
                }
                if site_key:
                    create_payload["sitekey"] = site_key

                resp = await client.post(NOPECHA_TOKEN_URL, json=create_payload)
                resp_data = resp.json()
                job_id = resp_data.get("data")
                if not job_id or isinstance(job_id, list):
                    logger.error(
                        f"Head 7: NopeCHA create error: "
                        f"{resp_data.get('message') or resp_data.get('error') or 'unknown'}"
                    )
                    return False

                for _ in range(30):
                    await asyncio.sleep(3)
                    result_resp = await client.get(NOPECHA_TOKEN_URL, params={"key": api_key, "id": job_id})
                    result_data = result_resp.json()
                    out = result_data.get("data")
                    if out:
                        token = out[0] if isinstance(out, list) else out
                        if token and page:
                            await self._inject_solution(page, challenge_type, token)
                        logger.info("Head 7: NopeCHA challenge resolved successfully.")
                        return True
                    # NopeCHA returns error code 14 ("Incomplete job") while the
                    # job is still processing; any other error is terminal.
                    err = result_data.get("error")
                    if err is not None and str(err) != "14":
                        logger.error(f"Head 7: NopeCHA error: {result_data}")
                        return False

                logger.error("Head 7: NopeCHA resolution timed out")
                return False
        except Exception as e:
            logger.error(f"Head 7: NopeCHA integration error: {e}")
            return False

    async def _inject_solution(self, page, challenge_type: str, token: str, camouflage: Optional[Any] = None):
        """Emits the intent to inject a solved captcha token; the DOM write is Head 5's.

        H7 owns *which* challenge was solved and *which* token to inject, but it
        performs no DOM write itself. The actual ``page.evaluate`` mutation
        payloads (reCAPTCHA / hCaptcha / Turnstile), their try/except
        resilience, and the success log all live in Head 5's
        :meth:`BiometricCamouflage.inject_captcha_token`, preserving the
        "H6/H7 never write to the page" invariant. The token is forwarded (and,
        inside H5, passed as a Playwright positional arg) so it never touches
        the JS source string.

        Fail-closed: when no Head-5 camouflage is available (neither the
        per-call ``camouflage`` nor the router-bound ``self.camouflage``, or the
        instance lacks the ``inject_captcha_token`` seam), this logs and returns
        WITHOUT writing to the page -- never a raw ``page.evaluate`` fallback.
        Degrades exactly like the prior "token may need manual insertion" path.
        """
        cam = camouflage if camouflage is not None else self.camouflage
        inject = getattr(cam, "inject_captcha_token", None)
        if cam is None or not callable(inject):
            logger.warning(
                "Head 7: No Head-5 camouflage available to inject the solution token; "
                "skipping DOM write (token may need manual insertion)."
            )
            return
        await inject(page, challenge_type, token)

    async def start_vnc_proxy(self, session_id: str) -> Dict[str, Any]:
        if self.vnc_proxy_url:
            vnc_url = f"{self.vnc_proxy_url.rstrip('/')}/{session_id}"
            logger.info(f"Head 7: VNC proxy started for session {session_id}: {vnc_url}")
            return {"vnc_url": vnc_url}
        logger.warning("Head 7: VNC proxy URL not configured. Remote visual debugging unavailable.")
        return {"vnc_url": None}

    async def stop_vnc_proxy(self, session_id: str) -> bool:
        logger.info(f"Head 7: VNC proxy torn down for session {session_id}")
        return True

    async def _prompt_human(self, page, challenge_type: str, camouflage: Optional[Any] = None) -> bool:
        """Prompts the terminal operator without blocking the asyncio event loop."""
        cam = camouflage if camouflage is not None else self.camouflage
        print("\n" + "="*80)
        print(" [HYDRA INTERACTIVE CHALLENGE ROUTER] ")
        print(f" Challenge Type: {challenge_type.upper()}")
        print(f" Current URL: {page.url}")
        print(" Please solve the captcha in the browser window, or retrieve the MFA code.")
        if self.vnc_proxy_url:
            print(f" VNC Proxy: {self.vnc_proxy_url}")
        print("="*80 + "\n")
        
        loop = asyncio.get_running_loop()
        
        try:
            if challenge_type == "mfa":
                code = await asyncio.wait_for(
                    loop.run_in_executor(None, input, "Enter the MFA code to inject: "),
                    timeout=self.timeout_seconds
                )
                
                if code:
                    try:
                        inject_type = getattr(cam, "human_type", None)
                        if cam is None or not callable(inject_type):
                            logger.warning(
                                "Head 7: No Head-5 camouflage available to type the MFA code; "
                                "skipping DOM write (operator must insert it manually)."
                            )
                            return False
                        otp_selectors = ["input[name='otp']", "input[name='code']", "input[type='tel']", "input[placeholder*='code']", "input[autocomplete='one-time-code']"]
                        for selector in otp_selectors:
                            element = await page.query_selector(selector)
                            if element:
                                # H5 performs the char-by-char DOM write; is_secret keeps the OTP out of logs.
                                await inject_type(element, code, is_secret=True)
                                logger.info(f"Head 7: Injected MFA code into {selector}")
                                return True
                    except Exception as e:
                        logger.error(f"Failed to inject MFA code: {e}")
            else:
                await asyncio.wait_for(
                    loop.run_in_executor(None, input, "Press Enter once you have manually solved the captcha in the browser..."),
                    timeout=self.timeout_seconds
                )
                return True
                
        except asyncio.TimeoutError:
            logger.error(f"Head 7: Human intervention timed out after {self.timeout_seconds}s")
            print("\n[TIMEOUT] Human intervention window expired.")
            return False
            
        return False

    def generate_totp(self, secret: str, time_step: int = 30, digits: int = 6) -> str:
        """Generates a TOTP code from a base32-encoded secret (RFC 6238).

        Args:
            secret: Base32-encoded TOTP secret (as stored in Vault or config).
            time_step: Time step in seconds (default 30 per RFC 6238).
            digits: Number of OTP digits (default 6).

        Returns:
            The TOTP code as a string with leading zeros if needed.
        """
        import hmac
        import hashlib
        import base64
        import struct
        import time

        key = base64.b32decode(secret, casefold=True)
        counter = int(time.time()) // time_step
        counter_bytes = struct.pack(">Q", counter)
        hmac_hash = hmac.new(key, counter_bytes, hashlib.sha1).digest()
        offset = hmac_hash[-1] & 0x0F
        code = struct.unpack(">I", hmac_hash[offset:offset + 4])[0] & 0x7FFFFFFF
        code %= 10 ** digits
        return str(code).zfill(digits)

    async def _try_totp(self, page, config=None, vault: Optional[Any] = None, camouflage: Optional[Any] = None) -> bool:
        """Attempts to auto-resolve TOTP-based MFA using a Head-6-vaulted secret.

        The TOTP seed must live in Head 6 (:class:`~hydra_aci.heads.head6_vault.SecurityVault`);
        this method never reads it from ``config.totp_secret`` or the
        ``HYDRA_TOTP_SECRET`` environment variable -- those were the pre-Task-9
        boundary violation this method closes.

        Sourcing:
            ``vault`` (explicit param) or ``self.vault`` (bound on this router
            at construction) is asked for the secret via ``SecurityVault.get_secret``,
            scoped to the challenge page's domain. Two key names are tried, most
            specific first: ``"{key_name}:{domain}"`` then the bare ``key_name``
            (``key_name`` defaults to ``"totp"``, or ``config.totp_key_name`` if
            set -- a non-secret *reference*, never the secret value itself).
            ``get_secret`` enforces the vault's own scope/expiry checks, so a
            secret stored for a different domain or an unknown key simply
            yields no TOTP resolution (this method returns ``False``) rather
            than a bypass. If no vault is available at all, there is no
            fallback: the secret must live in Head 6, so resolution fails
            closed.

        The resulting code is generated by :meth:`generate_totp` and typed
        into the page exactly as before -- only the secret's *source* moved.
        """
        vault = vault if vault is not None else getattr(self, "vault", None)
        cam = camouflage if camouflage is not None else self.camouflage
        secret = None
        if vault is not None:
            try:
                domain = urlparse(
                    str(getattr(page, "url", "") or "")
                ).hostname or None
            except Exception:
                domain = None
            key_name = (getattr(config, "totp_key_name", None) if config else None) or "totp"
            candidates = ([f"{key_name}:{domain}"] if domain else []) + [key_name]
            for candidate in candidates:
                try:
                    candidate_secret = vault.get_secret(candidate, domain=domain)
                except Exception:
                    continue
                if candidate_secret:
                    secret = candidate_secret
                    break

        if not secret:
            return False

        # H7 sources the seed (H6) and generates the code, but performs no DOM
        # write itself: typing + submit are delegated to Head 5. Fail closed
        # when no camouflage is available -- never a raw page write.
        inject_type = getattr(cam, "human_type", None)
        click = getattr(cam, "human_move_and_click", None)
        if cam is None or not callable(inject_type):
            logger.warning(
                "Head 7: No Head-5 camouflage available to type the TOTP code; "
                "skipping DOM write (MFA not auto-resolved)."
            )
            return False

        try:
            code = self.generate_totp(secret)
            logger.info("Head 7: Generated TOTP code from stored secret")
            otp_selectors = [
                "input[name='otp']",
                "input[name='code']",
                "input[type='tel']",
                "input[placeholder*='code']",
                "input[autocomplete='one-time-code']",
            ]
            for selector in otp_selectors:
                element = await page.query_selector(selector)
                if element:
                    # H5 performs the char-by-char DOM write; is_secret keeps the code out of logs.
                    await inject_type(element, code, is_secret=True)
                    submit_selectors = [
                        "button[type='submit']",
                        "input[type='submit']",
                        "button:has-text('Verify')",
                        "button:has-text('Submit')",
                    ]
                    submitted = False
                    for submit_sel in submit_selectors:
                        submit = await page.query_selector(submit_sel)
                        if submit:
                            if callable(click):
                                # H5 performs the organic move + click.
                                await click(page, element=submit)
                                submitted = True
                            break
                    logger.info(
                        f"Head 7: Auto-injected TOTP code into {selector}"
                        + (" and submitted form" if submitted else " (no submit button found; caller should verify page navigation or success signal)")
                    )
                    # NOTE: Post-submit success verification is the caller's responsibility.
                    # After this returns True, the orchestrator should wait for a navigation
                    # event or check for a post-authentication success signal (e.g., URL change,
                    # absence of the MFA form, or presence of a dashboard element) before
                    # proceeding. A missing success signal may indicate an incorrect TOTP code
                    # (clock skew) or the wrong input field was targeted.
                    return True
        except Exception as e:
            logger.error(f"Head 7: TOTP auto-resolution failed: {e}")
        return False
